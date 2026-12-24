import ast
import contextlib
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("code_scout", ROOT / "templates/console/code_scout.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class ScoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.write("old.py", "def old():\n    return 1\n")
        self.commit("2001-01-01T00:00:00+0000")
        self.write("new.py", "def new():\n    return 2\n")
        self.commit("2002-01-01T00:00:00+0000")
        self.calls = []
        self.serial = 0
        self.invalid = False
        self.scout = m.Scout(self.root, chat=self.chat, gpu_free=lambda: 20000, ps=lambda: {"models": []}, now=lambda: 42, sleep=lambda seconds: None)

    def git(self, *args, env=None):
        return subprocess.check_output(["git", "-C", str(self.root), *args], stderr=subprocess.DEVNULL, env=env).decode()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, date):
        self.git("add", ".")
        self.git("commit", "-qm", "fixture", env=dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date))

    def chat(self, **request):
        self.calls.append(request)
        if request["keep_alive"] == 0:
            return {}
        if request["model"] == m.REVIEW_MODEL:
            return {"message": {"content": "invalid"}} if self.invalid else {"verdict": "keep", "reason": "evidenced", "missing_evidence": "", "category": "bug", "confidence": 0.8, "evidence": "app.py:1 fails on empty input"}
        self.serial += 1
        chunk = json.loads(request["messages"][0]["content"].split("\n", 1)[1])["chunk"]
        return {"proposals": [dict(title="Issue number %d" % self.serial, kind="fix", paths=[chunk["path"]], lines="%d-%d" % (chunk["start"], chunk["end"]), problem="problem", evidence="code", suggestion="fix", acceptance="test")]}

    def state(self):
        with self.scout._locked():
            return self.scout._load()

    def seed(self, count=1, status="candidate"):
        self.scout.step()
        state = self.state()
        original = state["proposals"][0]
        state["proposals"] = []
        for i in range(count):
            p = json.loads(json.dumps(original))
            p.update(id=str(i), title="Unique issue %d" % i, status=status)
            p["lines"] = "%d-%d" % (i + 1, i + 1)  # adjusted for MIN_KEEP_SCORE gate: distinct lines so copies do not overlap
            p["fingerprint"] = m.fingerprint(p["title"], p["paths"])
            state["proposals"].append(p)
        state["cursor"]["exhausted"] = True
        self.scout._save(state)
        self.calls.clear()

    def test_order_cursor_wrap_and_dirty_last(self):
        self.assertEqual([x[2] for x in self.scout._files()], ["old.py", "new.py"])
        self.scout.step()
        other = m.Scout(self.root, chat=self.chat)
        state = self.state()
        self.assertEqual(other._next(state)["path"], "new.py")
        self.assertEqual(other._next(state)["path"], "old.py")
        self.write("old.py", "# changed\n")
        self.assertEqual([x[2] for x in self.scout._files()], ["new.py", "old.py"])
        self.git("add", "old.py")
        self.assertEqual(self.scout._files()[-1][2], "old.py")

    def test_skips(self):
        for name in (".env.py", "token.py", "credential.py", "target/a.py", "graphify-out/a.py", "node_modules/a.js", ".claude/a.py", "generated.py", "a.lock"):
            self.write(name, "pass\n")
        self.write("binary.py", "\0binary")
        self.write("auto.py", "# @generated\n")
        (self.root / "outside.py").symlink_to("/etc/passwd")
        self.commit("2003-01-01T00:00:00+0000")
        state = self.state()
        self.assertEqual({self.scout._next(state)["path"] for _ in range(4)}, {"old.py", "new.py"})

    def test_chunks(self):
        text = "".join("def f%d():\n%s\n" % (i, "    pass\n" * 380) for i in range(24))
        result = list(m.chunks("large.py", text))
        self.assertGreater(len(text), 65536)
        self.assertEqual("".join(c["code"] for c in result), text)
        self.assertTrue(all(len(c["code"]) <= 6000 for c in result))
        for c in result:
            self.assertEqual(c["sha1"], m.sha(c["code"]))
            self.assertEqual(c["code"], "".join(text.splitlines(True)[c["start"] - 1:c["end"]]))
        self.assertTrue(any(c["code"].startswith("def ") for c in result[1:]))

    def test_usage_retry_and_split(self):
        chunk = self.scout._next(self.state())
        payload = self.chat(model=m.SCOUT_MODEL, keep_alive="10m",
                            messages=[{"content": "prompt\n" + json.dumps({"chunk": chunk})}])
        second = dict(payload["proposals"][0], title="Another unrelated defect")
        payload["proposals"].append(second)
        replies = [{"message": {"content": "bad"}, "prompt_eval_count": 3, "eval_count": 2},
                   {"message": {"content": json.dumps(payload)}, "prompt_eval_count": 4, "eval_count": 3}]
        self.scout.chat = mock.Mock(side_effect=replies)
        state = self.state()
        self.scout._scout(state, chunk)
        shares = [p["usage"]["scout"] for p in state["proposals"]]
        self.assertEqual([r["input"] for r in shares], [4, 3])
        self.assertEqual([r["output"] for r in shares], [3, 2])
        self.assertTrue(all(r["cache_read"] == r["cache_write"] == 0 and not r["partial"] for r in shares))
        self.scout._save(state)
        self.assertEqual(self.state()["proposals"][0]["usage"]["scout"], shares[0])

    def test_legacy_review_usage_accumulates(self):
        self.seed()
        state = self.state()
        proposal = state["proposals"][0]
        proposal.pop("usage")
        self.scout._save(state)
        state = self.state()
        proposal = state["proposals"][0]
        reply = {"message": {"content": json.dumps(dict(verdict="drop", reason="no", missing_evidence="", category="hardening", confidence=0.2, evidence=""))},
                 "prompt_eval_count": 5, "eval_count": 2}
        self.scout.chat = mock.Mock(side_effect=[dict(reply, message={"content": "bad"}), reply, {}, reply, {}])
        self.scout._review(state, [proposal])
        self.scout._save(state)
        self.scout.review_end_bulk("rereview")
        state = self.state()
        proposal = state["proposals"][0]
        self.scout._review(state, [proposal])
        self.assertEqual(proposal["usage"]["review"], dict(input=15, output=6, cache_read=0, cache_write=0, partial=False))
        self.assertTrue(proposal["usage"]["scout"]["partial"])

    def test_missing_and_failed_usage(self):
        usage = self.scout._usage()
        self.scout.chat = mock.Mock(side_effect=[{"message": {"content": "bad"}, "prompt_eval_count": 8, "eval_count": 1}, TimeoutError()])
        with self.assertRaises(TimeoutError):
            self.scout._structured(m.SCOUT_MODEL, "", self.scout._scout_schema(), usage=usage)
        self.assertEqual(usage, dict(input=8, output=1, cache_read=0, cache_write=0, partial=True))
        self.scout.chat = mock.Mock(return_value={"proposals": []})
        usage = self.scout._usage()
        self.assertEqual(self.scout._structured(m.SCOUT_MODEL, "", self.scout._scout_schema(), usage=usage), {"proposals": []})
        self.assertTrue(usage["partial"])

    def test_blacklist_exact_fuzzy_rebuild(self):
        self.seed(status="kept")
        state = self.state()
        p = state["proposals"][0]
        self.assertTrue(self.scout._duplicate(p, state))
        copy = dict(p, title=p["title"] + " now")
        copy["fingerprint"] = m.fingerprint(copy["title"], copy["paths"])
        self.assertTrue(self.scout._duplicate(copy, state))
        self.assertEqual(self.scout.stats, {"exact_duplicates": 1, "fuzzy_duplicates": 1})
        (self.scout.directory / "blacklist.json").write_text("broken")
        self.scout.snapshot()
        index = json.loads((self.scout.directory / "blacklist.json").read_text())
        self.assertIn(p["fingerprint"], index)

    def test_full_decide_refill_revision(self):
        self.seed(10, "kept")
        self.assertEqual(self.scout.step()["state"], "full")
        self.assertFalse(self.calls)
        snap = self.scout.snapshot()
        with self.assertRaises(ValueError):
            self.scout.decide("0", "dismissed", snap["revision"] - 1)
        with self.assertRaises(ValueError):
            self.scout.decide("unknown", "agreed", snap["revision"])
        self.scout.decide("0", "dismissed", snap["revision"])
        self.assertEqual(self.scout.pending_count(), 9)
        self.assertEqual(self.scout.step()["state"], "scouting")
        self.assertEqual(len(self.scout.snapshot()["proposals"]), 11)
        self.assertNotIn("evidence", self.scout.snapshot()["proposals"][0])
        self.assertIn("evidence", self.scout.detail("0"))

    def test_gpu_blocks_without_review(self):
        self.seed(10)
        self.scout.gpu_free = lambda: 12287
        self.assertEqual(self.scout.step()["state"], "waiting_gpu")
        self.assertEqual(self.calls, [])

    def test_unreachable_ollama_ends_the_step_at_once_and_logs_once(self):
        self.scout.reachable = lambda: False
        for _ in range(2):
            self.assertEqual(self.scout.step()["state"], "waiting_ollama")
        self.assertEqual(self.calls, [])
        rows = [r for r in self.scout.read_activity(50) if r["kind"] == "error"]
        self.assertEqual(len(rows), 1)
        self.assertIn("Ollama not reachable", rows[0]["detail"])
        self.scout.reachable = lambda: True
        self.assertNotEqual(self.scout.step()["state"], "waiting_ollama")

    def test_batch_unload_confirm(self):
        self.seed(10)
        self.scout.gpu_free = lambda: 12288
        self.assertEqual(self.scout.step()["state"], "reviewing")
        self.assertEqual(self.scout.pending_count(), 10)
        self.assertEqual(len(self.calls), 11)
        self.assertEqual(self.calls[-1]["keep_alive"], 0)
        self.assertTrue(all(c["timeout"] >= 300 for c in self.calls))
        self.seed(1)
        self.scout.ps = lambda: {"models": [{"name": m.REVIEW_MODEL}]}
        self.assertEqual(self.scout.step()["state"], "error")

    def test_pause_cuts_review_batch_and_unloads(self):
        self.seed(10)
        stop = threading.Event()
        self.scout.stop_event = stop
        reviewed = []
        chat = self.chat

        def pausing_chat(**request):
            if request["model"] == m.REVIEW_MODEL and request["keep_alive"] != 0:
                reviewed.append(1)
                if len(reviewed) == 3:
                    stop.set()
            return chat(**request)
        self.scout.chat = pausing_chat
        result = self.scout.step()
        self.assertEqual(result["state"], "paused")
        self.assertIn("3 of 10", result["detail"])
        self.assertEqual(len(reviewed), 3)
        self.assertEqual(self.calls[-1]["keep_alive"], 0)
        self.assertFalse(self.scout.reviewing)
        statuses = [p["status"] for p in self.state()["proposals"]]
        self.assertEqual(statuses.count("kept"), 3)
        self.assertEqual(statuses.count("candidate"), 7)

    def test_cursor_saved_only_after_chunk(self):
        before = self.state()["cursor"]
        seen = []
        chat = self.chat

        def watching_chat(**request):
            seen.append(self.state()["cursor"])
            return chat(**request)
        self.scout.chat = watching_chat
        self.scout.step()
        self.assertEqual(seen[0], before)
        self.assertEqual(self.state()["cursor"]["path"], "old.py")

    def test_invalid_json_retries_error(self):
        self.seed()
        self.invalid = True
        self.scout.step()
        self.assertEqual(self.scout.detail("0")["status"], "candidate")
        self.assertEqual(len(self.calls), 3)
        self.assertIsNone(self.scout.detail("0")["review"])
        self.assertEqual(self.scout.detail("0")["step_failure"]["stage"], "review")

    def test_review_exception_is_bug_and_preserves_usage(self):
        self.seed()
        calls = []
        def broken(**kw):
            if kw["keep_alive"] == 0:
                return {}
            calls.append(kw)
            raise RuntimeError("SECRET_FROM_ENV")
        self.scout.chat = broken
        self.scout.step()
        proposal = self.scout.detail("0")
        self.assertEqual(proposal["status"], "candidate")
        self.assertEqual(len(calls), 2)
        self.assertTrue(proposal["usage"]["review"]["partial"])
        failure = proposal["step_failure"]
        self.assertEqual(failure["kind"], "harness_bug")
        self.assertNotIn("SECRET_FROM_ENV", json.dumps(failure))
        self.assertEqual(self.state()["proposals"][0]["step_failure"], failure)

    def test_manual_failure_resolution_preserves_usage_and_dismisses(self):
        self.seed()
        self.invalid = True
        self.scout.step()
        usage = self.scout.detail('0')['usage']
        self.assertIn('step_failure', self.scout.detail('0'))
        self.scout.resolve_step_failure('0')
        self.assertNotIn('step_failure', self.scout.detail('0'))
        self.assertEqual(self.scout.detail('0')['usage'], usage)
        self.scout.resolve_step_failure('0', dismiss=True)
        self.assertEqual(self.scout.detail('0')['owner']['decision'], 'dismissed')
        self.assertEqual(self.scout.detail('0')['status'], 'dismissed')
        with self.scout._locked():
            state = self.scout._load()
            state['step_failure'] = dict(stage='scout', error='broken')
            self.scout._save(state)
        self.scout.resolve_step_failure('scan')
        self.assertIsNone(self.scout.snapshot()['step_failure'])

    def test_good_step_clears_an_old_scan_failure(self):
        with self.scout._locked():
            state = self.scout._load()
            state['step_failure'] = dict(stage='scout', error='Step failed (URLError)')
            self.scout._save(state)
        self.assertNotEqual(self.scout.step()['state'], 'error')
        self.assertIsNone(self.scout.snapshot()['step_failure'])

    def test_legacy_queue_without_failure_or_usage(self):
        self.seed()
        with self.scout._locked():
            state = self.scout._load()
            state.pop("step_failure", None)
            for proposal in state["proposals"]:
                proposal.pop("step_failure", None)
                proposal.pop("usage", None)
            self.scout._save(state)
        self.assertIsNone(self.scout.snapshot()["step_failure"])
        self.scout.step()
        proposal = self.scout.detail("0")
        self.assertEqual(proposal["status"], "kept")
        self.assertNotIn("step_failure", proposal)
        self.assertIn("review", proposal["usage"])

    def test_stale(self):
        self.seed()
        self.write("old.py", "# changed\n")
        self.scout.step()
        self.assertEqual(self.scout.detail("0")["status"], "stale")
        self.assertNotIn("step_failure", self.scout.detail("0"))
        self.assertEqual(len(self.calls), 1)  # unload only, no review

    def test_scout_schema_retry_and_empty_sweep(self):
        self.scout.chat = lambda **kw: {"message": {"content": "not json"}}
        self.assertEqual(self.scout.step()["state"], "error")
        self.assertEqual(self.scout.pending_count(), 0)
        failure = self.scout.snapshot()["step_failure"]
        self.assertEqual(failure["stage"], "scout")
        self.assertEqual(self.state()["step_failure"], failure)
        self.scout.chat = lambda **kw: {"proposals": []}
        self.assertEqual(self.scout.step()["state"], "scouting")

    def test_drop_index_and_loop_poll(self):
        self.seed()
        def drop(**kw):
            if kw["keep_alive"] == 0:
                return {}
            return {"verdict": "drop", "reason": "unsupported", "missing_evidence": "reproduction", "category": "smell", "confidence": 0.3, "evidence": "no concrete failing path"}
        self.scout.chat = drop
        self.scout.step()
        self.assertEqual(self.scout.detail("0")["status"], "dropped")
        self.assertEqual(self.scout.pending_count(), 0)
        scout = self.scout
        class Stop:
            stopped = False
            def is_set(self):
                return self.stopped
            def wait(self, interval):
                self.interval = interval
                self.stopped = True
        stop = Stop()
        scout.step = lambda: {"state": "waiting_gpu", "detail": "waiting for GPU"}
        scout.poll_interval = 7
        scout.run_forever(stop, interval=1)
        self.assertEqual(stop.interval, 7)

    def test_review_end_bulk(self):
        for action in ("rereview", "clear"):
            with self.subTest(action=action):
                self.seed(5, "kept")
                state = self.state()
                for p, status in zip(state["proposals"], ("dropped", "stale", "error", "dropped", "kept")):
                    p["status"] = status
                    p["review"] = {"verdict": "drop", "reason": "r"}
                    p["owner"] = {"decision": None, "at": None}
                state["proposals"][3]["owner"] = {"decision": "dismissed", "at": 1}   # owner decided: untouched
                self.scout._save(state)
                self.assertIn(state["proposals"][0]["fingerprint"], json.loads((self.scout.directory / "blacklist.json").read_text()))
                self.assertEqual(self.scout.review_end_bulk(action), 3)
                after = {p["id"]: p for p in self.state()["proposals"]}
                if action == "rereview":
                    self.assertEqual([after[i]["status"] for i in "01234"], ["candidate"] * 3 + ["dropped", "kept"])
                    self.assertTrue(all(after[i]["review"] is None for i in "012"))
                else:
                    self.assertEqual(sorted(after), ["3", "4"])
                    blacklist = json.loads((self.scout.directory / "blacklist.json").read_text())
                    self.assertNotIn(state["proposals"][0]["fingerprint"], blacklist)
                kinds = [row["kind"] for row in self.scout.read_activity()]
                self.assertEqual(kinds[0], "rereview" if action == "rereview" else "cleared")
                self.assertEqual(self.scout.review_end_bulk(action), 0)
        with self.assertRaises(ValueError):
            self.scout.review_end_bulk("nope")

    def test_decide_during_model_and_busy(self):
        for review in (False, True):
            with self.subTest(review=review):
                self.seed(2, "kept")
                state = self.state()
                for proposal in state["proposals"]:
                    proposal["owner"] = {"decision": None, "at": None}
                self.scout._save(state)
                if review:
                    state = self.state()
                    state["proposals"][1]["status"] = "candidate"
                    self.scout._save(state)
                entered, release = threading.Event(), threading.Event()
                chat = self.chat
                def blocked(**kw):
                    entered.set()
                    if not release.wait(3):
                        raise RuntimeError("test timed out")
                    return chat(**kw)
                self.scout.chat = blocked
                revision = self.scout.snapshot()["revision"]
                worker = threading.Thread(target=self.scout.step)
                worker.start()
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(self.scout.step(), {"state": "busy"})
                    self.scout.decide("0", "dismissed", revision)
                    self.assertEqual(self.scout.detail("0")["owner"]["decision"], "dismissed")
                    self.assertEqual(self.scout.snapshot()["pending"], 0 if review else 1)
                finally:
                    release.set()
                    worker.join(4)
                    self.scout.chat = chat
                self.assertFalse(worker.is_alive())
                self.assertEqual(self.scout.detail("0")["owner"]["decision"], "dismissed")

    def test_cached_git_and_lazy_reads(self):
        calls = []
        def git(*args):
            calls.append(args)
            return self.git(*args)
        self.scout.git = git
        read_text = Path.read_text
        reads = []
        def read(path, *args, **kwargs):
            if path.suffix == ".py":
                reads.append(path.name)
            return read_text(path, *args, **kwargs)
        with mock.patch.object(Path, "read_text", read):
            self.scout.step()
        self.assertEqual(reads, ["old.py"])
        self.assertLessEqual(len(calls), 5)
        calls.clear()
        self.scout.step()
        self.assertEqual(len(calls), 2)
        self.write("new.py", "pass\n")
        calls.clear()
        self.scout._files()
        self.assertEqual(len(calls), 4)

    def test_precise_lock_names(self):
        for name in ("clock.py", "block.rs", "Cargo.lock", "keyboard_locks.png"):
            self.write(name, "pass\n")
        self.commit("2003-01-01T00:00:00+0000")
        state = self.state()
        paths = {self.scout._next(state)["path"] for _ in range(5)}
        self.assertTrue({"clock.py", "block.rs"} <= paths)
        self.assertNotIn("Cargo.lock", paths)

    def test_proposal_revision_survives_worker_save(self):
        self.seed(2, "kept")
        revision = self.scout.snapshot()["revision"]
        state = self.state()
        self.scout._save(state)
        self.scout.decide("0", "dismissed", revision)
        with self.assertRaises(ValueError):
            self.scout.decide("0", "agreed", self.scout.snapshot()["revision"])
        state = self.state()
        state["proposals"][1]["title"] = "Updated"
        self.scout._save(state)
        with self.assertRaises(ValueError):
            self.scout.decide("1", "agreed", revision)

    def test_bad_citation_skips_only_one_and_persists(self):
        def chat(**kw):
            good = self.chat(**kw)["proposals"][0]
            return {"proposals": [dict(good, lines="999-1000"), good]}
        self.scout.chat = chat
        self.assertEqual(self.scout.step()["state"], "scouting")
        self.assertEqual(len(self.scout.snapshot()["proposals"]), 1)
        other = m.Scout(self.root)
        self.assertEqual(other.snapshot()["stats"]["bad_citation"], 1)
        self.assertEqual(json.loads((self.scout.directory / "queue.json").read_text())["stats"]["bad_citation"], 1)

    def test_unload_poll_and_options(self):
        self.seed()
        sleeps = []
        self.scout.sleep = sleeps.append
        responses = iter([{"models": [{"name": m.REVIEW_MODEL}]}, {"models": []}])
        self.scout.ps = lambda: next(responses)
        self.assertEqual(self.scout.step()["state"], "reviewing")
        self.assertEqual(sleeps, [1])
        self.assertTrue(all("options" not in call for call in self.calls))
        self.assertTrue(all(call["model"] == m.REVIEW_MODEL for call in self.calls))
        self.seed()
        sleeps.clear()
        self.scout.ps = lambda: {"models": [{"name": m.REVIEW_MODEL}]}
        self.assertEqual(self.scout.step()["state"], "error")
        self.assertEqual(sleeps, [1] * 30)

    def test_reviewer_leaves_placement_to_ollama(self):
        self.seed()
        self.assertEqual(self.scout.step()["state"], "reviewing")
        self.assertNotIn("options", self.calls[0])
        self.assertEqual(self.calls[0]["model"], m.REVIEW_MODEL)

    def test_index_poll_no_writes_and_corrupt_queue(self):
        self.seed(status="kept")
        with mock.patch.object(self.scout, "_atomic", wraps=self.scout._atomic) as atomic:
            self.scout.snapshot()
            self.scout.detail("0")
            atomic.assert_not_called()
            (self.scout.directory / "blacklist.json").write_text("{}")
            self.scout.snapshot()
            self.assertEqual(atomic.call_count, 1)
        (self.scout.directory / "queue.json").write_text("broken")
        snapshot = self.scout.snapshot()
        self.assertEqual(snapshot["proposals"], [])
        self.assertEqual(snapshot["stats"]["corrupt_queue"], 1)
        self.assertEqual((self.scout.directory / "queue.json.corrupt-42").read_text(), "broken")
        self.assertEqual(self.scout.snapshot()["stats"]["corrupt_queue"], 1)

    def test_constants(self):
        tree = ast.parse((ROOT / "templates/console/voice/brain.py").read_text())
        constants = {n.targets[0].id: ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id in {"MODEL", "OPTIONS", "KEEP_ALIVE"}}
        self.assertEqual((m.SCOUT_MODEL, m.OPTIONS, m.KEEP_ALIVE), (constants["MODEL"], constants["OPTIONS"], constants["KEEP_ALIVE"]))

    def test_default_mode_writes_bugfix_state_and_stamps_mode(self):
        default_scout = m.Scout(self.root)
        self.assertEqual(default_scout.mode, "bugfix")
        self.assertEqual(default_scout.directory, (self.root / ".claude/harness/state/code_scout").resolve())
        self.assertEqual(self.scout.step()["state"], "scouting")
        queue_path = self.root / ".claude/harness/state/code_scout/queue.json"
        self.assertTrue(queue_path.exists())
        snap = default_scout.snapshot()
        self.assertEqual(snap["mode"], "bugfix")
        self.assertEqual(len(snap["proposals"]), 1)
        self.assertEqual(snap["proposals"][0]["mode"], "bugfix")
        pid = snap["proposals"][0]["id"]
        self.assertEqual(default_scout.detail(pid)["mode"], "bugfix")
        # Legacy queue entries without a mode field still render cleanly in snapshot().
        raw = json.loads(queue_path.read_text())
        raw["proposals"][0].pop("mode", None)
        queue_path.write_text(json.dumps(raw))
        self.assertEqual(default_scout.snapshot()["proposals"][0]["mode"], "bugfix")

    def test_consolidate_mode_isolated_state(self):
        self.assertEqual(set(m.MODES), {"bugfix", "consolidate", "design"})
        consolidate = m.Scout(self.root, mode="consolidate", chat=self.chat, gpu_free=lambda: 20000, ps=lambda: {"models": []}, now=lambda: 42, sleep=lambda seconds: None)
        self.assertEqual(consolidate.mode, "consolidate")
        self.assertEqual(consolidate.directory, (self.root / ".claude/harness/state/code_scout_consolidate").resolve())
        self.assertEqual(consolidate.snapshot()["mode"], "consolidate")
        # Bugfix step + review populates bugfix queue, cursor, and blacklist.
        self.seed(1, "kept")
        bugfix_bl = json.loads((self.scout.directory / "blacklist.json").read_text())
        self.assertEqual(len(bugfix_bl), 1)
        self.assertEqual(consolidate.snapshot()["proposals"], [])
        self.assertEqual(consolidate.snapshot()["cursor"], {})
        self.assertEqual(json.loads((consolidate.directory / "blacklist.json").read_text()), {})
        # Consolidate writes only to state/code_scout_consolidate and stamps mode='consolidate'.
        self.assertEqual(consolidate.step()["state"], "scouting")
        self.assertTrue((self.root / ".claude/harness/state/code_scout_consolidate/queue.json").exists())
        csnap = consolidate.snapshot()
        self.assertEqual(csnap["mode"], "consolidate")
        self.assertEqual(len(csnap["proposals"]), 1)
        self.assertEqual(csnap["proposals"][0]["mode"], "consolidate")
        self.assertEqual(consolidate.detail(csnap["proposals"][0]["id"])["mode"], "consolidate")
        self.assertEqual(csnap["cursor"]["path"], "old.py")
        # Bugfix state is untouched by consolidate activity.
        bsnap = self.scout.snapshot()
        self.assertEqual(bsnap["mode"], "bugfix")
        self.assertEqual(len(bsnap["proposals"]), 1)
        self.assertEqual(bsnap["proposals"][0]["id"], "0")
        self.assertEqual(json.loads((consolidate.directory / "blacklist.json").read_text()), {})
        self.assertEqual(json.loads((self.scout.directory / "blacklist.json").read_text()), bugfix_bl)

    def test_unknown_mode_raises_value_error(self):
        for bad in ("unknown", "", None, 123, []):
            with self.assertRaises(ValueError):
                m.Scout(self.root, mode=bad)
        self.assertFalse((self.root / ".claude/harness/state/code_scout_unknown").exists())

    def test_stop_saves_state_and_unloads_both_models(self):
        self.scout.step()
        stop_event = threading.Event()
        self.scout.stop_event = stop_event
        before_rev = self.scout.snapshot()["revision"]
        before_cursor = self.scout.snapshot()["cursor"]
        self.calls.clear()
        result = self.scout.stop()
        self.assertTrue(stop_event.is_set())
        self.assertEqual(result, {"state": "stopped", "mode": "bugfix", "cursor": before_cursor})
        after = self.scout.snapshot()
        self.assertGreater(after["revision"], before_rev)
        self.assertEqual(after["cursor"], before_cursor)
        self.assertEqual(len(after["proposals"]), 1)
        unloaded = [(c["model"], c["keep_alive"]) for c in self.calls]
        self.assertEqual(unloaded, [(m.SCOUT_MODEL, 0), (m.REVIEW_MODEL, 0)])
        # Even if scout unload fails, reviewer unload is still attempted.
        self.calls.clear()
        self.scout.ps = lambda: {"models": [{"name": m.SCOUT_MODEL}]}
        with self.assertRaises(RuntimeError):
            self.scout.stop(attempts=1)
        self.assertEqual([(c["model"], c["keep_alive"]) for c in self.calls], [(m.SCOUT_MODEL, 0), (m.REVIEW_MODEL, 0)])

    def test_mode_seams_overridable(self):
        self.write("notes.md", "# Title\n\nSome text here.\n")
        self.commit("2003-01-01T00:00:00+0000")
        prop_schema = dict(m.PROPOSAL_SCHEMA, properties=dict(m.PROPOSAL_SCHEMA["properties"], kind={"enum": ["stale", "trim"]}))
        custom_scout_schema = {"type": "object", "properties": {"proposals": {"type": "array", "items": prop_schema, "maxItems": 2}}, "required": ["proposals"]}
        custom_review_schema = {"type": "object", "properties": {"verdict": {"enum": ["keep", "drop"]}, "reason": {"type": "string"}, "missing_evidence": {"type": "string"}, "lost_facts": {"type": "array", "items": {"type": "string"}}}, "required": ["verdict", "reason", "missing_evidence", "lost_facts"]}

        class CustomScout(m.Scout):
            KINDS = ("stale", "trim")
            SCOUT_SCHEMA = custom_scout_schema
            REVIEW_SCHEMA = custom_review_schema
            force_stale = False

            def _eligible(self, name):
                return not self._is_skipped_path(name) and (self.project / name).suffix == ".md"

            def _chunks(self, path, text):
                yield {"path": path, "start": 1, "end": len(text.splitlines()), "code": text, "sha1": m.sha(text)}

            def _propose(self, state, chunk):
                return self._structured(m.SCOUT_MODEL, "doc prompt", self._scout_schema())["proposals"]

            def _review_payload(self, proposal):
                if self.force_stale:
                    return None
                return {"proposal": proposal, "custom": True}

            def _review_gate(self, proposal, review):
                return bool(review["verdict"] == "keep" and not review.get("lost_facts"))

        seen = []

        def custom_chat(**request):
            seen.append(request)
            if request["keep_alive"] == 0:
                return {}
            if request["model"] == m.SCOUT_MODEL:
                self.assertEqual(request["format"], custom_scout_schema)
                return {"proposals": [dict(title="Trim duplicate note", kind="trim", paths=["notes.md"], lines="1-3", problem="dup", evidence="notes.md", suggestion="trim", acceptance="check")]}
            self.assertEqual(request["format"], custom_review_schema)
            self.assertIn('"custom": true', request["messages"][0]["content"])
            return {"verdict": "keep", "reason": "ok", "missing_evidence": "", "lost_facts": ["2026-01-01"]}

        scout = CustomScout(self.root, mode="consolidate", chat=custom_chat, gpu_free=lambda: 20000, ps=lambda: {"models": []}, now=lambda: 42, sleep=lambda s: None)
        res = scout.step()
        self.assertEqual(res, {"state": "scouting", "detail": "notes.md:1"})
        snap = scout.snapshot()
        self.assertEqual(snap["mode"], "consolidate")
        self.assertEqual(len(snap["proposals"]), 1)
        pid = snap["proposals"][0]["id"]
        self.assertEqual(snap["proposals"][0]["kind"], "trim")
        self.assertEqual(snap["proposals"][0]["mode"], "consolidate")
        with scout._locked():
            state = scout._load()
            state["cursor"]["exhausted"] = True
            scout._save(state)
        self.assertEqual(scout.step()["state"], "reviewing")
        detail = scout.detail(pid)
        self.assertEqual(detail["status"], "dropped")
        self.assertEqual(detail["review"]["lost_facts"], ["2026-01-01"])
        # _review_payload returning None marks proposal stale.
        with scout._locked():
            state = scout._load()
            state["proposals"][0]["status"] = "candidate"
            scout._save(state)
        scout.force_stale = True
        self.assertEqual(scout.step()["state"], "reviewing")
        self.assertEqual(scout.detail(pid)["status"], "stale")

    def test_cli_mode(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            m.main(["--project", str(self.root), "--status"])
        self.assertEqual(json.loads(out.getvalue())["mode"], "bugfix")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            m.main(["--project", str(self.root), "--mode", "consolidate", "--status"])
        self.assertEqual(json.loads(out.getvalue())["mode"], "consolidate")
        self.assertTrue((self.root / ".claude/harness/state/code_scout_consolidate").is_dir())
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                m.main(["--project", str(self.root), "--mode", "invalid", "--status"])

    def fakes(self):
        return dict(chat=self.chat, gpu_free=lambda: 20000, ps=lambda: {"models": []}, now=lambda: 42, sleep=lambda seconds: None)

    def test_design_mode_isolated_state(self):
        self.assertEqual(m.MODES["design"], "code_scout_design")
        scouts = {mode: m.Scout(self.root, mode=mode, **self.fakes()) for mode in ("bugfix", "consolidate", "design")}
        dirs = {mode: scout.directory for mode, scout in scouts.items()}
        self.assertEqual(len(set(dirs.values())), 3)
        self.assertEqual(dirs["design"], (self.root / ".claude/harness/state/code_scout_design").resolve())
        self.assertEqual(scouts["design"].step()["state"], "scouting")
        self.assertTrue((dirs["design"] / "queue.json").exists())
        snap = scouts["design"].snapshot()
        self.assertEqual(snap["mode"], "design")
        self.assertEqual([p["mode"] for p in snap["proposals"]], ["design"])
        for mode in ("bugfix", "consolidate"):
            self.assertFalse((dirs[mode] / "queue.json").exists())
            self.assertFalse((dirs[mode] / "activity.jsonl").exists())
            self.assertEqual(scouts[mode].snapshot()["proposals"], [])
            self.assertEqual(scouts[mode].snapshot()["cursor"], {})

    def test_gather_candidates_hook_called(self):
        seen = []

        class Gathering(m.Scout):
            def gather_candidates(self):
                chunk = self.scan_chunk
                seen.append(chunk["path"])
                return [dict(title="Gathered contrast issue", kind="fix", paths=[chunk["path"]], lines="%d-%d" % (chunk["start"], chunk["start"]), problem="p", evidence="e", suggestion="s", acceptance="a")]

        scout = Gathering(self.root, mode="design", **self.fakes())
        self.assertEqual(scout.step()["state"], "scouting")
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.calls, [])
        proposals = scout.snapshot()["proposals"]
        self.assertEqual([(p["title"], p["status"], p["paths"]) for p in proposals], [("Gathered contrast issue", "candidate", [seen[0]])])
        self.assertEqual(scout.read_activity()[0]["kind"], "candidate")

    def test_candidate_identity_hook_used(self):
        class Fixed(m.Scout):
            def candidate_identity(self, candidate):
                return "rule:contrast"

        scout = Fixed(self.root, mode="design", **self.fakes())
        self.assertEqual(scout.step()["state"], "scouting")
        first = scout.snapshot()["proposals"]
        self.assertEqual(len(first), 1)
        pid = first[0]["id"]
        self.assertEqual(scout.detail(pid)["identity"], "rule:contrast")
        # A second candidate with a different title and the same identity is suppressed.
        self.assertEqual(scout.step()["state"], "scouting")
        self.assertEqual([p["id"] for p in scout.snapshot()["proposals"]], [pid])
        # Still suppressed after the first is dropped.
        with scout._locked():
            state = scout._load()
            state["proposals"][0]["status"] = "dropped"
            state["cursor"]["exhausted"] = False
            scout._save(state)
        self.assertEqual(scout.step()["state"], "scouting")
        self.assertEqual([(p["id"], p["status"]) for p in scout.snapshot()["proposals"]], [(pid, "dropped")])
        self.assertEqual(self.serial, 3)
        # Default None: two differently titled candidates are both kept, with no identity field.
        self.scout.step()
        self.scout.step()
        titles = [p["title"] for p in self.scout.snapshot()["proposals"]]
        self.assertEqual(len(titles), 2)
        self.assertNotEqual(titles[0], titles[1])
        for p in self.scout.snapshot()["proposals"]:
            self.assertNotIn("identity", self.scout.detail(p["id"]))

    def queue_on_disk(self):
        return json.loads((self.scout.directory / "queue.json").read_text())

    def test_step_phase_scout_runs_scout_only(self):
        # A saved candidate and an exhausted cursor: phase=None would review now; phase='scout' must not.
        self.seed()
        self.assertTrue(str(self.scout.directory).startswith(self.temp.name))
        result = self.scout.step(phase="scout")
        self.assertEqual(result["state"], "scouting")
        self.assertTrue(self.calls)
        self.assertEqual([c["model"] for c in self.calls], [m.SCOUT_MODEL] * len(self.calls))
        saved = self.queue_on_disk()["proposals"]
        self.assertEqual(sorted(p["status"] for p in saved), ["candidate", "candidate"])
        self.assertIn("Issue number 2", [p["title"] for p in saved])
        with self.assertRaises(ValueError):
            self.scout.step(phase="bogus")

    def test_step_review_refuses_without_gpu_lease(self):
        self.seed()
        before = (self.scout.directory / "queue.json").read_bytes()
        probes = []
        self.scout.reachable = lambda: probes.append(1) or True
        with mock.patch.dict(os.environ):
            os.environ.pop("HX_GPU_LEASE", None)
            result = self.scout.step(phase="review")
        self.assertEqual(result["state"], "refused")
        self.assertEqual(self.calls, [])
        self.assertEqual(probes, [])
        self.assertEqual((self.scout.directory / "queue.json").read_bytes(), before)

    def test_step_review_sigterm_unloads_reviewer_and_keeps_candidates(self):
        self.seed()
        sentinel = lambda signum, frame: None
        original = signal.signal(signal.SIGTERM, sentinel)
        self.addCleanup(signal.signal, signal.SIGTERM, original)
        chat = self.chat
        def preempting(**request):
            if request["model"] == m.REVIEW_MODEL and request["keep_alive"] != 0:
                os.kill(os.getpid(), signal.SIGTERM)
            return chat(**request)
        self.scout.chat = preempting
        with mock.patch.dict(os.environ, {"HX_GPU_LEASE": "lease-1"}):
            result = self.scout.step(phase="review")
        self.assertEqual(result["state"], "preempted")
        self.assertIn((m.REVIEW_MODEL, 0), [(c["model"], c["keep_alive"]) for c in self.calls])
        saved = self.queue_on_disk()["proposals"]
        self.assertEqual([(p["id"], p["status"]) for p in saved], [("0", "candidate")])
        self.assertNotIn("step_failure", saved[0])
        self.assertIs(signal.getsignal(signal.SIGTERM), sentinel)

    def test_step_second_concurrent_call_returns_busy(self):
        self.assertTrue(str(self.scout.directory).startswith(self.temp.name))
        probes = []
        self.scout.reachable = lambda: probes.append(1) or True
        with (self.scout.directory / "step.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for phase in (None, "scout", "review"):
                self.assertEqual(self.scout.step(phase=phase), {"state": "busy"})
            self.assertEqual(self.scout.step(), {"state": "busy"})
        self.assertEqual(self.calls, [])
        self.assertEqual(probes, [])
        # Released after the holder closes, and after each step() call.
        self.assertEqual(self.scout.step()["state"], "scouting")
        self.assertEqual(self.scout.step()["state"], "scouting")

    def test_scout_request_sets_num_thread(self):
        self.scout.step(phase="scout")
        scout_calls = [c for c in self.calls if c["model"] == m.SCOUT_MODEL]
        self.assertTrue(scout_calls)
        for call in scout_calls:
            self.assertEqual(call["options"], {"num_gpu": 0, "num_thread": max(1, os.cpu_count() // 2)})
        self.write(".claude/harness/config.json", json.dumps({"proposer": {"scout_threads": 3}}))
        self.calls.clear()
        self.scout.step(phase="scout")
        scout_calls = [c for c in self.calls if c["model"] == m.SCOUT_MODEL]
        self.assertTrue(scout_calls)
        for call in scout_calls:
            self.assertEqual(call["options"]["num_thread"], 3)

    def test_main_phase_flag_passed_to_step(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out = io.StringIO()
            with mock.patch.object(m.Scout, "step", return_value={"state": "ok"}) as mocked_step, contextlib.redirect_stdout(out):
                m.main(["--project", tmpdir, "--mode", "bugfix", "--once", "--phase", "review"])
            mocked_step.assert_called_once_with(phase="review")
            self.assertEqual(json.loads(out.getvalue().splitlines()[-1]), {"state": "ok"})
            err = io.StringIO()
            with mock.patch.object(m.Scout, "step", return_value={"state": "ok"}) as bad_step, contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    m.main(["--project", tmpdir, "--mode", "bugfix", "--once", "--phase", "invalid"])
            self.assertEqual(ctx.exception.code, 2)
            bad_step.assert_not_called()


if __name__ == "__main__":
    unittest.main()
