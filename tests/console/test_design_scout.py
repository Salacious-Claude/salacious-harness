import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
CONSOLE_DIR = ROOT / "templates/console"
if str(CONSOLE_DIR) not in sys.path:
    sys.path.insert(0, str(CONSOLE_DIR))

import code_scout
import design_scout


def _finding(**overrides):
    base = {
        "antipattern": "low-contrast-text",
        "name": "Low contrast muted text",
        "description": "Body copy uses #999 on #fff, failing contrast guidance.",
        "severity": "high",
        "file": "src/ui/app.css",
        "line": 12,
        "snippet": "color: #999999;",
        "category": "accessibility",
        "advisory": False,
    }
    base.update(overrides)
    return base


def _ok_result(findings, returncode=0):
    return {
        "returncode": returncode,
        "stdout": json.dumps(findings),
        "stderr": "",
        "timed_out": False,
        "oversized": False,
        "cancelled": False,
    }



GENERIC = "Step failed (DetectorError)"

class DesignScoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runner_calls = []
        self.review_calls = []
        self.runner_fn = lambda argv, cwd, timeout, max_bytes, cancel=None: _ok_result([])
        self.review_reply = lambda request: {
            "verdict": "keep",
            "reason": "Source evidence confirms contrast issue.",
            "missing_evidence": "",
            "suggestion": "Use a darker foreground token with >=4.5:1 contrast.",
            "acceptance": "Foreground token meets WCAG AA contrast in src/ui/app.css.",
        }

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def fake_runner(self, argv, cwd, timeout, max_bytes, cancel=None):
        self.runner_calls.append({"argv": list(argv), "cwd": cwd, "timeout": timeout, "max_bytes": max_bytes, "cancel": cancel})
        return self.runner_fn(argv, cwd, timeout, max_bytes, cancel)

    def fake_chat(self, **request):
        if request.get("keep_alive") == 0:
            return {}
        self.review_calls.append(request)
        return {"message": {"content": json.dumps(self.review_reply(request))}}

    def make_scout(self, **kwargs):
        defaults = dict(
            chat=self.fake_chat,
            gpu_free=lambda: 20000,
            ps=lambda: {"models": []},
            now=lambda: 100,
            sleep=lambda _s: None,
            runner=self.fake_runner,
        )
        defaults.update(kwargs)
        return design_scout.DesignScout(self.root, **defaults)

    def test_empty_array(self):
        self.write("src/ui/app.css", ".muted { color: #333; }\n")
        self.runner_fn = lambda *a, **kw: _ok_result([])
        scout = self.make_scout()
        res = scout.step()
        self.assertEqual(res["state"], "scouting")
        self.assertEqual(len(self.runner_calls), 1)
        self.assertEqual(scout.snapshot()["proposals"], [])

    def test_findings_to_candidates(self):
        self.write("src/ui/app.css", "\n" * 11 + "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: _ok_result([_finding(file="./src/ui/app.css")])
        scout = self.make_scout()
        self.assertEqual(scout.mode, "design")
        self.assertEqual(scout.directory, (self.root / ".claude/harness/state/code_scout_design").resolve())

        res = scout.step()
        self.assertEqual(res["state"], "scouting")
        snap = scout.snapshot()
        self.assertEqual(snap["mode"], "design")
        self.assertEqual(len(snap["proposals"]), 1)
        pid = snap["proposals"][0]["id"]
        detail = scout.detail(pid)
        self.assertEqual(detail["title"], "Low contrast muted text")
        self.assertEqual(detail["kind"], "change")
        self.assertEqual(detail["paths"], ["src/ui/app.css"])
        self.assertEqual(detail["lines"], [12])
        self.assertEqual(detail["problem"], "Body copy uses #999 on #fff, failing contrast guidance.")
        self.assertEqual(detail["evidence"], "color: #999999;")
        self.assertEqual(detail["status"], "candidate")
        self.assertFalse(detail["advisory"])

        review_res = scout.step()
        self.assertEqual(review_res["state"], "reviewing")
        reviewed = scout.detail(pid)
        self.assertEqual(reviewed["status"], "kept")
        self.assertEqual(reviewed["suggestion"], "Use a darker foreground token with >=4.5:1 contrast.")
        self.assertEqual(reviewed["acceptance"], "Foreground token meets WCAG AA contrast in src/ui/app.css.")

        snap_after = scout.snapshot()
        scout.decide(pid, "agreed", snap_after["revision"])
        self.assertEqual(scout.detail(pid)["owner"]["decision"], "agreed")
        self.assertEqual(scout.pending_count(), 0)

    def test_advisory_finding(self):
        self.write("src/ui/app.css", ".card { box-shadow: 0 2px 8px #000; }\n")
        self.runner_fn = lambda *a, **kw: _ok_result([
            _finding(antipattern="heavy-shadow", name="Heavy elevation shadow", line=1, snippet="box-shadow: 0 2px 8px #000;", advisory=True),
        ])
        scout = self.make_scout()
        self.assertEqual(scout.step()["state"], "scouting")
        snap = scout.snapshot()
        self.assertEqual(len(snap["proposals"]), 1)
        self.assertTrue(snap["proposals"][0]["advisory"])
        detail = scout.detail(snap["proposals"][0]["id"])
        self.assertTrue(detail["advisory"])
        self.assertEqual(detail["status"], "candidate")

    def test_exit_2_is_success(self):
        self.write("src/ui/app.css", "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: _ok_result([_finding(line=1)], returncode=2)
        scout = self.make_scout()
        res = scout.step()
        self.assertEqual(res["state"], "scouting")
        self.assertEqual(len(scout.snapshot()["proposals"]), 1)

    def assert_generic_failure(self, res, *secrets):
        """Detector failures surface only the sanitized step failure, never raw detector text."""
        self.assertEqual(res["state"], "error")
        self.assertEqual(res["detail"], GENERIC)
        failure = res["step_failure"]
        self.assertEqual(failure["stage"], "scout")
        self.assertEqual(failure["kind"], "harness_bug")
        self.assertEqual(failure["error"], GENERIC)
        self.assertEqual(failure["actual"], "step could not produce a valid outcome")
        self.assertIsInstance(failure["paths"], list)
        dumped = json.dumps(res)
        for secret in secrets:
            self.assertNotIn(secret, dumped)

    def test_exit_1_is_error(self):
        self.write("src/ui/app.css", "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: {
            "returncode": 1,
            "stdout": "",
            "stderr": "fatal detector crash",
            "timed_out": False,
            "oversized": False,
            "cancelled": False,
        }
        scout = self.make_scout()
        res = scout.step()
        self.assert_generic_failure(res, "fatal detector crash", "exit code 1")

        # Any other non-0/2 exit code is also an error.
        scout.start()
        self.runner_fn = lambda *a, **kw: {
            "returncode": 3,
            "stdout": "[]",
            "stderr": "",
            "timed_out": False,
            "oversized": False,
            "cancelled": False,
        }
        res3 = scout.step()
        self.assert_generic_failure(res3, "exit code 3")

    def test_missing_executable_error(self):
        self.write("src/ui/app.css", "color: #999999;\n")

        def raise_missing(*_a, **_kw):
            raise FileNotFoundError("npx")

        self.runner_fn = raise_missing
        scout = self.make_scout()
        res = scout.step()
        self.assert_generic_failure(res, "npx")

    def test_malformed_output_error(self):
        self.write("src/ui/app.css", "color: #999999;\n")
        for label, bad_stdout in (
            ("invalid_json", "{not valid json"),
            ("non_array", json.dumps({"findings": []})),
            ("missing_fields", json.dumps([{"name": "only name"}])),
        ):
            with self.subTest(case=label):
                scout = self.make_scout()
                scout.start()
                self.runner_fn = lambda *_a, _s=bad_stdout, **_kw: {
                    "returncode": 0,
                    "stdout": _s,
                    "stderr": "",
                    "timed_out": False,
                    "oversized": False,
                    "cancelled": False,
                }
                res = scout.step()
                self.assert_generic_failure(res, "alformed")

    def test_oversized_output_error(self):
        self.write("src/ui/app.css", "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: {
            "returncode": -9,
            "stdout": "[{\"truncated\":",
            "stderr": "",
            "timed_out": False,
            "oversized": True,
            "cancelled": False,
        }
        scout = self.make_scout()
        res = scout.step()
        self.assert_generic_failure(res, "exceeded")

    def test_timeout_error(self):
        self.write("src/ui/app.css", "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: {
            "returncode": -9,
            "stdout": "",
            "stderr": "",
            "timed_out": True,
            "oversized": False,
            "cancelled": False,
        }
        scout = self.make_scout()
        res = scout.step()
        self.assert_generic_failure(res, "timed out")

        # All five error modes surface the same generic detail (sanitized: no raw detector text).
        details = {res["detail"]}
        for fn in (
            lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("npx")),
            lambda *a, **kw: {"returncode": 1, "stdout": "", "stderr": "boom", "timed_out": False, "oversized": False, "cancelled": False},
            lambda *a, **kw: {"returncode": 0, "stdout": "not-json", "stderr": "", "timed_out": False, "oversized": False, "cancelled": False},
            lambda *a, **kw: {"returncode": -9, "stdout": "", "stderr": "", "timed_out": False, "oversized": True, "cancelled": False},
        ):
            scout.start()
            self.runner_fn = fn
            r = scout.step()
            self.assert_generic_failure(r, "boom", "npx", "exceeded")
            details.add(r["detail"])
        self.assertEqual(details, {GENERIC})

    def test_path_escape_rejected(self):
        self.write("src/ui/good.css", "color: #999999;\n")
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        outside_file = Path(outside_dir.name) / "secret.css"
        outside_file.write_text("body { color: red; }\n", encoding="utf-8")
        symlink_path = self.root / "src/ui/escape.css"
        symlink_path.symlink_to(outside_file)

        bad_findings = [
            _finding(antipattern="abs", name="Absolute path", file="/etc/passwd", line=1),
            _finding(antipattern="dotdot1", name="Parent traversal", file="../secret.css", line=1),
            _finding(antipattern="dotdot2", name="Nested traversal", file="src/ui/../../secret.css", line=1),
            _finding(antipattern="symlink", name="Symlink escape", file="src/ui/escape.css", line=1),
        ]
        for bad in bad_findings:
            self.assertIsNone(design_scout.finding_to_candidate(bad, self.root))

        good = _finding(antipattern="ok", name="Valid finding", file="src/ui/good.css", line=1)
        self.runner_fn = lambda *a, **kw: _ok_result(bad_findings + [good])
        scout = self.make_scout()
        self.assertEqual(scout.step()["state"], "scouting")
        proposals = scout.snapshot()["proposals"]
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["paths"], ["src/ui/good.css"])

    def test_absolute_path_inside_root_made_relative(self):
        # Impeccable 4.10.0 reports absolute file paths.
        self.write("src/ui/good.css", "color: #999999;\n")
        inside = _finding(antipattern="ok", name="Absolute inside", file=str((self.root / "src/ui/good.css").resolve()), line=1)
        cand = design_scout.finding_to_candidate(inside, self.root)
        self.assertIsNotNone(cand)
        self.assertEqual(cand["paths"], ["src/ui/good.css"])
        root_itself = _finding(antipattern="root", name="Root", file=str(self.root.resolve()), line=1)
        self.assertIsNone(design_scout.finding_to_candidate(root_itself, self.root))
        via_symlink = _finding(antipattern="sym", name="Abs symlink", file=str(self.root / "src/ui/escape.css"), line=1)
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        target = Path(outside_dir.name) / "x.css"
        target.write_text("a{}\n", encoding="utf-8")
        (self.root / "src/ui/escape.css").symlink_to(target)
        self.assertIsNone(design_scout.finding_to_candidate(via_symlink, self.root))

    def test_file_level_finding_located_by_snippet(self):
        # Impeccable gives line 0 for CSS in an HTML <style>; the snippet is often a summary.
        self.write("src/ui/page.html", "<html>\n<style>\n h1 {\n  background-clip:   text;\n }\n .x { color: #999999; }\n</style>\n")
        literal = design_scout.finding_to_candidate(_finding(file="src/ui/page.html", line=0), self.root)
        self.assertEqual(literal["lines"], [6])
        summary = design_scout.finding_to_candidate(
            _finding(file="src/ui/page.html", line=0, antipattern="gradient-text",
                     snippet="background-clip: text + gradient"), self.root)
        self.assertEqual(summary["lines"], [4])
        self.write("src/ui/dot.html", "<style>\n.spin{animation:x 1s infinite}\n.pane>h3 .live{width:7px}\n</style>\n")
        prose = design_scout.finding_to_candidate(
            _finding(file="src/ui/dot.html", line=0, antipattern="pulsing-dot",
                     snippet='.pane>h3 .live — 7x7px dot with infinite "breathe"'), self.root)
        self.assertEqual(prose["lines"], [3])
        self.assertEqual(design_scout.locate_snippet(self.root / "src/ui/dot.html", "just prose words here"), 0)
        self.assertEqual(design_scout.locate_snippet(self.root / "src/ui/page.html", ""), 0)
        self.assertEqual(design_scout.locate_snippet(self.root / "src/ui/missing.html", "color"), 0)
        cited = design_scout.finding_to_candidate(_finding(file="src/ui/page.html", line=2), self.root)
        self.assertEqual(cited["lines"], [2])

    def test_bad_line_rejected(self):
        self.write("src/ui/app.css", "color: #999999;\n")
        bad_lines = [-1, -50, True, False, "12", 1.5, None]
        file_level = design_scout.finding_to_candidate(
            _finding(antipattern="whole", name="File level", line=0, snippet="nothing like this here"), self.root)
        self.assertIsNotNone(file_level)
        self.assertEqual(file_level["lines"], [])
        findings = [_finding(antipattern=f"bad-{i}", name=f"Bad line {i}", line=val) for i, val in enumerate(bad_lines)]
        for f in findings:
            self.assertIsNone(design_scout.finding_to_candidate(f, self.root))

        valid = _finding(antipattern="good", name="Good line", line=1)
        self.runner_fn = lambda *a, **kw: _ok_result(findings + [valid])
        scout = self.make_scout()
        self.assertEqual(scout.step()["state"], "scouting")
        proposals = scout.snapshot()["proposals"]
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["lines"], [1])

    def test_autodetect_ui_dirs(self):
        self.write("web/index.html", "<h1>Hi</h1>\n")
        self.write("styles/theme.scss", "$fg: #111;\n")
        self.write("src/components/Button.tsx", "export const Button = () => <button />;\n")
        self.write("src/views/Home.vue", "<template><div /></template>\n")
        self.write("src/widgets/Card.svelte", "<div />\n")
        self.write("src/legacy/Modal.jsx", "export default () => <div />;\n")
        self.write("src/base/reset.css", "* { box-sizing: border-box; }\n")
        self.write("backend/main.py", "print('hello')\n")
        self.write("README.md", "# Docs\n")
        for skipped in code_scout.SKIP_DIRS:
            self.write(f"{skipped}/pkg/index.html", "<div>ignored</div>\n")

        scout = self.make_scout()
        self.assertEqual(
            scout.scan_dirs(),
            [
                "src/base",
                "src/components",
                "src/legacy",
                "src/views",
                "src/widgets",
                "styles",
                "web",
            ],
        )

    def test_config_paths_override(self):
        self.write("custom_ui/app.css", "body {}\n")
        self.write("other_ui/index.html", "<div />\n")
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        (self.root / "link_out").symlink_to(outside_dir.name)
        self.write(
            ".claude/harness/config.json",
            json.dumps({
                "design_scout": {
                    "paths": ["custom_ui", "../escape", "/tmp", "link_out", "does_not_exist"]
                }
            }),
        )

        scout = self.make_scout()
        self.assertEqual(scout.scan_dirs(), ["custom_ui"])

    def test_no_ui_dir_idle(self):
        self.write("src/server.py", "def run():\n    return 1\n")
        self.write("node_modules/pkg/index.html", "<div>skip</div>\n")
        scout = self.make_scout()
        res = scout.step()
        self.assertEqual(res, {"state": "idle", "detail": "no UI folder found"})
        self.assertEqual(self.runner_calls, [])

    def test_restart_dedupe(self):
        self.write("src/ui/app.css", "\n" * 30 + "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: _ok_result([_finding(line=10, snippet="color:   #999999;")])
        first = self.make_scout()
        self.assertEqual(first.step()["state"], "scouting")
        self.assertEqual(first.step()["state"], "reviewing")
        self.assertEqual(len(first.snapshot()["proposals"]), 1)

        # New DesignScout on same state dir sees the same finding at a different line and whitespace.
        self.runner_fn = lambda *a, **kw: _ok_result([_finding(line=25, snippet="  color: #999999;\n")])
        second = self.make_scout()
        self.assertEqual(second.step()["state"], "scouting")
        self.assertEqual(len(second.snapshot()["proposals"]), 1)

    def test_dropped_stays_dropped(self):
        self.write("src/ui/app.css", "\n" * 10 + "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: _ok_result([_finding(line=11, snippet="color: #999999;")])
        self.review_reply = lambda _req: {
            "verdict": "drop",
            "reason": "Decorative disabled state.",
            "missing_evidence": "",
            "suggestion": "",
            "acceptance": "",
        }
        scout = self.make_scout()
        self.assertEqual(scout.step()["state"], "scouting")
        self.assertEqual(scout.step()["state"], "reviewing")
        proposals = scout.snapshot()["proposals"]
        self.assertEqual(len(proposals), 1)
        pid = proposals[0]["id"]
        self.assertEqual(proposals[0]["status"], "dropped")

        # Later cycle on the same scout does not re-propose it.
        self.assertEqual(scout.step()["state"], "scouting")
        self.assertEqual([(p["id"], p["status"]) for p in scout.snapshot()["proposals"]], [(pid, "dropped")])

        # After restart, still not re-proposed.
        restarted = self.make_scout()
        self.assertEqual(restarted.step()["state"], "scouting")
        self.assertEqual([(p["id"], p["status"]) for p in restarted.snapshot()["proposals"]], [(pid, "dropped")])

        # After a code change moves the finding's line, still not re-proposed.
        self.write("src/ui/app.css", "\n" * 40 + "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: _ok_result([_finding(line=41, snippet="  color:  #999999; ")])
        self.assertEqual(restarted.step()["state"], "scouting")
        self.assertEqual([(p["id"], p["status"]) for p in restarted.snapshot()["proposals"]], [(pid, "dropped")])

    def test_error_latched_no_retry(self):
        self.write("src/ui/app.css", "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: {
            "returncode": 1,
            "stdout": "",
            "stderr": "detector failed",
            "timed_out": False,
            "oversized": False,
            "cancelled": False,
        }
        scout = self.make_scout()
        r1 = scout.step()
        self.assert_generic_failure(r1, "detector failed", "exit code")
        self.assertEqual(len(self.runner_calls), 1)

        # Repeated cycles do not call the runner.
        r2 = scout.step()
        self.assertEqual(r2, r1)
        self.assertEqual(len(self.runner_calls), 1)

        # Persisted across restarts: a new scout still does not call the runner.
        restarted = self.make_scout()
        r3 = restarted.step()
        self.assertEqual(r3, r1)
        self.assertEqual(len(self.runner_calls), 1)

        # The persisted latch holds only the generic text, never the detector stderr.
        self.assertEqual(restarted.snapshot()["cursor"].get("error"), GENERIC)
        self.assertNotIn("detector failed", json.dumps(restarted.snapshot()))

        # Explicit Start clears the latch so the next cycle calls the runner.
        self.runner_fn = lambda *a, **kw: _ok_result([])
        restarted.start()
        r4 = restarted.step()
        self.assertEqual(r4["state"], "scouting")
        self.assertEqual(len(self.runner_calls), 2)

    def test_legacy_raw_latch_not_echoed(self):
        # A state file written before the sanitized latch holds raw detector stderr in the cursor.
        self.write("src/ui/app.css", "color: #999999;\n")
        scout = self.make_scout()
        with scout._locked():
            state = scout._load(sync_stats=False)
            state["cursor"]["error"] = "Detector failed with exit code 1: TOKEN=sk-secret"
            state.pop("step_failure", None)
            scout._save(state, sync_stats=False)
        res = scout.step()
        self.assert_generic_failure(res, "sk-secret", "TOKEN")
        self.assertEqual(self.runner_calls, [])

    def test_detector_argv_pinned(self):
        self.assertEqual(design_scout.IMPECCABLE_VERSION, "4.10.0")
        self.assertEqual(design_scout.DETECT_ARGV, ["npx", "--yes", "impeccable@4.10.0", "detect", "--json"])
        self.write("frontend/index.html", "<main>Hello</main>\n")
        scout = self.make_scout()
        self.assertEqual(scout.step()["state"], "scouting")
        self.assertEqual(len(self.runner_calls), 1)
        argv = self.runner_calls[0]["argv"]
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[: len(design_scout.DETECT_ARGV)], design_scout.DETECT_ARGV)
        self.assertEqual(argv[-1], "frontend")

    def test_rubric_reaches_reviewer(self):
        rubric = design_scout.DESIGN_RUBRIC
        lower = rubric.lower()
        for term in (
            "impeccable",
            "audit.md",
            "accessibility",
            "performance",
            "theming",
            "responsiveness",
            "implementation integrity",
            "source evidence only",
            "no rendered scores",
        ):
            self.assertIn(term, lower)

        self.write("src/ui/app.css", "color: #999999;\n")
        self.runner_fn = lambda *a, **kw: _ok_result([_finding(line=1)])
        scout = self.make_scout()
        self.assertEqual(scout.step()["state"], "scouting")
        self.assertEqual(scout.step()["state"], "reviewing")
        self.assertEqual(len(self.review_calls), 1)
        prompt = self.review_calls[0]["messages"][0]["content"]
        self.assertIn(rubric, prompt)


if __name__ == "__main__":
    unittest.main()
