import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "templates/console/doc_dupes.py"
spec = importlib.util.spec_from_file_location("doc_dupes", MODULE_PATH)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class DocDupesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )

    def run_cli(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, str(MODULE_PATH), *args],
            cwd=cwd or self.root,
            capture_output=True,
            text=True,
        )

    def test_units_excludes_short_headings_and_fences_and_handles_bullets(self):
        doc = "\n".join([
            "# " + ("Long heading title " * 6).strip(),
            "",
            "Short paragraph under eighty characters.",
            "",
            "```python",
            "Fenced paragraph that is definitely longer than eighty characters "
            "and must never become a unit.",
            "```",
            "",
            "~~~md",
            "Tilde fenced paragraph that is also longer than eighty characters "
            "and must never become a unit.",
            "~~~",
            "",
            "> **Important** _workflow_ rule for `doc_dupes` checks",
            "> spanning two lines so the normalized text exceeds eighty chars.",
            "",
            "- First bullet item with enough prose to comfortably cross",
            "  the eighty character threshold on its indented continuation.",
            "2. Second numbered item that also crosses the eighty character",
            "   threshold when combined with its indented continuation line.",
        ]) + "\n"

        got = m.units(doc, "docs/sample.md")
        self.assertEqual(len(got), 3)
        self.assertEqual([(u["start"], u["end"]) for u in got], [(13, 14), (16, 17), (18, 19)])
        for u in got:
            self.assertEqual(set(u), {"path", "start", "end", "text", "norm"})
            self.assertEqual(u["path"], "docs/sample.md")
            self.assertGreaterEqual(len(u["norm"]), 80)

        self.assertEqual(
            got[0]["norm"],
            "important workflow rule for docdupes checks spanning two lines so the normalized text exceeds eighty chars.",
        )
        self.assertTrue(got[1]["norm"].startswith("first bullet item "))
        self.assertTrue(got[2]["norm"].startswith("second numbered item "))

    def test_build_index_exact_near_and_unrelated(self):
        exact_para = (
            "Every worker process validates incoming configuration files before loading\n"
            "runtime pipelines so malformed schemas fail early with clear diagnostics."
        )
        words40 = [f"word{i:02d}" for i in range(1, 41)]
        near_a = " ".join(words40)
        near_b = " ".join(words40[:-1] + ["changed40"])
        unrelated = " ".join(f"other{i:02d}" for i in range(1, 41))

        doc_a = f"# Doc A\n\n{exact_para}\n\n{near_a}\n"
        doc_b = f"# Doc B\n\nShort intro.\n\n{exact_para}\n\n{near_b}\n\n{unrelated}\n"

        index = m.build_index([("docs/a.md", doc_a), ("docs/b.md", doc_b)])

        self.assertEqual(len(index["exact"]), 1)
        exact_hit = index["exact"][0]
        expected_sha = hashlib.sha1(m.units(exact_para, "x")[0]["norm"].encode("utf-8")).hexdigest()
        self.assertEqual(exact_hit["sha"], expected_sha)
        self.assertEqual(exact_hit["a"], {"path": "docs/a.md", "lines": "3-4"})
        self.assertEqual(exact_hit["b"], {"path": "docs/b.md", "lines": "5-6"})

        self.assertEqual(len(index["near"]), 1)
        near_hit = index["near"][0]
        self.assertEqual(near_hit["a"], {"path": "docs/a.md", "lines": "6"})
        self.assertEqual(near_hit["b"], {"path": "docs/b.md", "lines": "8"})
        self.assertGreaterEqual(near_hit["jaccard"], 0.8)
        self.assertEqual(near_hit["jaccard"], round(32 / 34, 3))

    def test_hard_tokens_lost_tokens_and_covered(self):
        sample = (
            "See https://example.com/v2/spec.html and mailto:ops@example.com "
            "updated 2026-04-15 in templates/console/doc_dupes.py with `retry_limit` "
            "set to 45 and ratio 1.5."
        )
        self.assertEqual(
            m.hard_tokens(sample),
            {
                "https://example.com/v2/spec.html",
                "mailto:ops@example.com",
                "2026-04-15",
                "templates/console/doc_dupes.py",
                "retry_limit",
                "45",
                "1.5",
            },
        )
        self.assertEqual(m.hard_tokens("Check src/v3/worker.py now."), {"src/v3/worker.py"})

        # Number missing vs present
        self.assertFalse(m.covered("Timeout is 45 seconds.", "Timeout is configurable."))
        self.assertEqual(m.lost_tokens("Timeout is 45 seconds.", "Timeout is configurable."), ["45"])
        self.assertTrue(m.covered("Timeout is 45 seconds.", "Timeout stays 45 seconds."))
        self.assertTrue(m.covered("Timeout is 45 seconds.", "Changed.", "Keep 45 seconds."))

        # Path missing vs present
        self.assertFalse(m.covered("Configured in config/app.yaml.", "Configured in settings."))
        self.assertTrue(m.covered("Configured in config/app.yaml.", "See config/app.yaml for details."))

        # Date missing vs present
        self.assertFalse(m.covered("Deprecated since 2026-01-15.", "Deprecated recently."))
        self.assertTrue(m.covered("Deprecated since 2026-01-15.", "Effective 2026-01-15 onward."))

    def test_cache_round_trip(self):
        state_dir = self.root / "nested" / "state"
        self.assertIsNone(m.load_cache(state_dir, ("abc123", False)))

        index = {
            "exact": [{"sha": "0123456789", "a": {"path": "a.md", "lines": "1"}, "b": {"path": "b.md", "lines": "2"}}],
            "near": [],
        }
        m.save_cache(state_dir, ("abc123", False), index)
        self.assertTrue((state_dir / "dupes_index.json").is_file())
        self.assertEqual(m.load_cache(state_dir, ("abc123", False)), index)
        self.assertIsNone(m.load_cache(state_dir, ("def456", False)))
        self.assertIsNone(m.load_cache(state_dir, ("abc123", True)))

        (state_dir / "dupes_index.json").write_text("{corrupt", encoding="utf-8")
        self.assertIsNone(m.load_cache(state_dir, ("abc123", False)))

    def test_cli_loss_check_git_repo_scenarios(self):
        shared_para = (
            "Shared operational rule stating that all background workers flush checkpoints "
            "every 300 seconds to keep recovery deterministic."
        )
        unique_para = (
            "Unique retention rule stating that audit snapshots remain archived for exactly "
            "94721 seconds before automatic pruning begins."
        )
        orig_a = f"# Doc A\n\n{shared_para}\n\n{unique_para}\n"
        orig_b = f"# Doc B\n\n{shared_para}\n"
        orig_standing = "# Standing Rules\n\nOwner terms remain protected and require manual review before any edit lands.\n"

        self.write("docs/a.md", orig_a)
        self.write("docs/b.md", orig_b)
        self.write("docs/STANDING.md", orig_standing)

        self.git("init")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.git("add", ".")
        self.git("commit", "-m", "initial commit")

        # 1. Removing one copy of a paragraph that still exists in docs/b.md -> exit 0.
        self.write("docs/a.md", f"# Doc A\n\n{unique_para}\n")
        res = self.run_cli("--loss-check", "--base", "HEAD")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {"lost": [], "protected": []})

        # 2. Deleting a unique paragraph holding a number -> exit 1.
        self.write("docs/a.md", f"# Doc A\n\n{shared_para}\n")
        res = self.run_cli("--loss-check", "--base", "HEAD", "--root", str(self.root))
        self.assertEqual(res.returncode, 1, res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["protected"], [])
        self.assertEqual(payload["lost"], [{"path": "docs/a.md", "lines": "5", "tokens": ["94721"]}])

        # 3. Same deletion with a stale proposal covering its lines -> exit 0.
        proposal_path = self.root / "proposal.json"
        proposal_path.write_text(
            json.dumps({"kind": "stale", "removes": [{"path": "docs/a.md", "lines": "4-6"}]}),
            encoding="utf-8",
        )
        res = self.run_cli(
            "--loss-check", "--base", "HEAD", "--proposal", str(proposal_path), "--root", str(self.root)
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {"lost": [], "protected": []})

        # 4. Changing docs/STANDING.md -> exit 1 with protected list populated.
        self.write("docs/a.md", orig_a)
        self.write("docs/STANDING.md", orig_standing + "\nExtra standing note.\n")
        res = self.run_cli("--loss-check", "--base", "HEAD", "--root", str(self.root))
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual(json.loads(res.stdout), {"lost": [], "protected": ["docs/STANDING.md"]})

        # 5. Invalid base rev -> exit 2 with error on stderr.
        res = self.run_cli("--loss-check", "--base", "NONEXISTENT_REV", "--root", str(self.root))
        self.assertEqual(res.returncode, 2)
        self.assertTrue(res.stderr.strip())


if __name__ == "__main__":
    unittest.main()
