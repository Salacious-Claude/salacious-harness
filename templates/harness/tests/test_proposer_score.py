#!/usr/bin/env python3
"""Tests for proposer_daemon score fields, pass profile, drive and archived roots. Run directly."""
import json
import os
from pathlib import Path
import sys
import tempfile
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import proposer_daemon  # noqa: E402
import proposer_inbox  # noqa: E402
import proposer_profile  # noqa: E402

PROFILE_KEYS = {"ts", "project", "mode", "scout_model", "review_model", "wall_s",
                "tokens", "cpu_s", "candidates", "kept", "dropped", "scores"}


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _make_project(base, name):
    p = Path(base) / name
    (p / ".claude" / "harness").mkdir(parents=True, exist_ok=True)
    return str(p.resolve())


def _write_source(root, rel, line, text):
    """Write a 24-line file under root with text at the given 1-based line."""
    rows = ["value_%d = %d" % (n, n) for n in range(1, 25)]
    rows[line - 1] = text
    target = Path(root) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(rows) + "\n", encoding="utf-8")


def _home(tmp):
    home = Path(tmp) / "home"
    os.environ["HX_PROPOSER_HOME"] = str(home)
    return home, {"HX_PROPOSER_HOME": str(home)}


def _log_text(home):
    p = Path(home) / proposer_daemon.LOG_FILE
    return p.read_text(encoding="utf-8") if p.is_file() else ""


class _FakeScout:
    def __init__(self, state):
        self.state = state

    def snapshot(self):
        return {"proposals": [dict(p) for p in self.state["proposals"]]}

    def decide(self, proposal_id, decision, revision):
        return 1


def _daemon(tmp, env, *, runner, clock, state, archived_roots=lambda: set(),
            cpu_clock=lambda: 0.0, filer=None):
    fake_scout = Path(tmp) / "fake_code_scout.py"
    fake_scout.write_text("# fake\n", encoding="utf-8")
    return proposer_daemon.ProposerDaemon(
        "1.0.0",
        env=env,
        clock=clock,
        sleep=lambda _s: None,
        runner=runner,
        http_post=lambda _url, _payload: None,
        cpu_sampler=lambda: 1.0,
        proposer_enabled=lambda: True,
        spend_tripped=lambda: False,
        disk_tripped=lambda: False,
        scout_factory=lambda _r, mode="bugfix": _FakeScout(state),
        scout_locator=lambda _r: fake_scout,
        review_model="review-m",
        which=lambda _x: None,
        filer=filer,
        archived_roots=archived_roots,
        cpu_clock=cpu_clock,
    )


def test_sync_inbox_copies_score_fields():
    with tempfile.TemporaryDirectory() as tmp:
        home, env = _home(tmp)
        proj = _make_project(tmp, "proj")
        _write_source(proj, "src/app.py", 12, "name = None.name  # dereferences None")
        state = {"proposals": []}
        daemon =_daemon(tmp, env, runner=lambda cmd, **_k: _Proc(0, ""), clock=lambda: 100.0, state=state)
        snapshot = {"proposals": [{
            "id": "p1", "title": "Null deref", "kind": "fix", "paths": ["src/app.py"], "lines": "12-18",
            "status": "kept", "mode": "bugfix", "category": "correctness", "confidence": 0.9,
            "review_evidence": "line 12 dereferences None", "score": 0.87, "review_model": "qwen-review",
        }]}
        daemon._sync_inbox(proj, "bugfix", snapshot)
        events = [json.loads(l) for l in proposer_inbox.path(proj).read_text(encoding="utf-8").splitlines() if l.strip()]
        assert len(events) == 1, events
        ev = events[0]
        assert ev["ev"] == "add" and ev["id"] == "p1" and ev["title"] == "Null deref", ev
        assert ev["file"] == "src/app.py" and ev["line"] == 12, ev
        assert ev["category"] == "correctness", ev
        assert ev["confidence"] == 0.9, ev
        assert ev["evidence"] == "line 12 dereferences None", ev
        assert ev["score"] == 0.87, ev
        assert ev["model"] == "qwen-review", ev


def test_pass_appends_profile_line():
    with tempfile.TemporaryDirectory() as tmp:
        home, env = _home(tmp)
        proj = _make_project(tmp, "proj")
        _write_source(proj, "a.py", 12, "label = 'secret evidence text'")
        proposer_daemon.register_project(proj, home=home, clock=lambda: 50.0)
        now = [1000.0]
        cpu = [2.0]
        state = {"proposals": []}
        children = []

        def runner(cmd, **_kwargs):
            if cmd[0] == "git":
                return _Proc(0, "abc123\n" if "rev-parse" in cmd else "")
            children.append(cmd)
            now[0] += 5.0
            cpu[0] += 0.5
            if len(children) % 2 == 1 and not any(p["status"] == "candidate" for p in state["proposals"]):
                state["proposals"] = [
                    {"id": "p1", "title": "Secret title", "status": "candidate", "paths": ["a.py"],
                     "usage": {"scout": {"input": 100, "output": 20}, "review": {"input": 0, "output": 0}}},
                    {"id": "p2", "title": "Other title", "status": "candidate", "paths": ["b.py"],
                     "usage": {"scout": {"input": 10, "output": 2}, "review": {"input": 0, "output": 0}}},
                ]
                return _Proc(0, json.dumps({"state": "scouting", "detail": "chunk"}) + "\n")
            state["proposals"] = [
                {"id": "p1", "title": "Secret title", "status": "kept", "paths": ["a.py"], "lines": "12-14", "score": 0.8,
                 "review_evidence": "secret evidence text", "review_model": "review-m",
                 "usage": {"scout": {"input": 100, "output": 20}, "review": {"input": 50, "output": 5}}},
                {"id": "p2", "title": "Other title", "status": "dropped", "paths": ["b.py"],
                 "usage": {"scout": {"input": 10, "output": 2}, "review": {"input": 7, "output": 1}}},
            ]
            return _Proc(0, json.dumps({"state": "reviewed", "detail": "done"}) + "\n")

        daemon = _daemon(tmp, env, runner=runner, clock=lambda: now[0], state=state, cpu_clock=lambda: cpu[0])
        daemon.tick()
        assert len(children) == 2, children
        lines = [l for l in (home / "profile.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        assert len(lines) == 1, lines
        rec = json.loads(lines[0])
        assert set(rec) == PROFILE_KEYS, rec
        assert rec["project"] == proj and rec["mode"] == "bugfix", rec
        assert rec["review_model"] == "review-m", rec
        assert rec["wall_s"] == 10.0, rec
        assert rec["cpu_s"] == 1.0, rec
        assert rec["tokens"] == 195, rec
        assert rec["candidates"] == 2 and rec["kept"] == 1 and rec["dropped"] == 1, rec
        assert rec["scores"] == [0.8], rec
        assert "Secret title" not in lines[0] and "secret evidence" not in lines[0], lines[0]

        # a tick that runs no child appends no line
        daemon.archived_roots = lambda: {proj}
        daemon.tick()
        assert len([l for l in (home / "profile.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]) == 1
        daemon.archived_roots = lambda: set()

        # a failing profile append is logged and does not stop the tick
        real_append = proposer_profile.append

        def _boom(_home, _record):
            raise OSError("disk full")

        proposer_profile.append = _boom
        try:
            before_children = len(children)
            st = daemon.tick()
        finally:
            proposer_profile.append = real_append
        assert len(children) > before_children, children
        assert isinstance(st, dict) and st.get("state") == "running", st
        assert proposer_daemon.load_projects(home)[proj]["last_pass"] == now[0], proposer_daemon.load_projects(home)
        assert "profile write failed" in _log_text(home), _log_text(home)
        assert len([l for l in (home / "profile.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]) == 1


def test_manual_drive_stops_picks():
    with tempfile.TemporaryDirectory() as tmp:
        home, env = _home(tmp)
        proj = _make_project(tmp, "proj")
        proposer_daemon.register_project(proj, home=home, clock=lambda: 50.0)
        now = [1000.0]
        children = []
        filed = []

        def runner(cmd, **_kwargs):
            if cmd[0] == "git":
                return _Proc(0, "abc123\n" if "rev-parse" in cmd else "")
            children.append(cmd)
            return _Proc(0, json.dumps({"state": "scouting", "detail": "chunk"}) + "\n")

        def clock():
            now[0] += 3600.0
            return now[0]

        daemon = _daemon(tmp, env, runner=runner, clock=clock, state={"proposals": []},
                         filer=lambda title, detail, key: filed.append((title, key)))
        proposer_daemon.set_drive("manual", home=home)
        for _ in range(6):
            st = daemon.tick()
            assert st["state"] == "manual", st
            assert st["project"] is None, st
        assert children == [], children
        assert filed == [], filed
        assert daemon._stuck == {}, daemon._stuck
        assert "stuck" not in _log_text(home), _log_text(home)
        assert "fault" not in _log_text(home), _log_text(home)
        assert not (home / "profile.jsonl").exists()


def test_archived_project_skipped_until_unarchived():
    with tempfile.TemporaryDirectory() as tmp:
        home, env = _home(tmp)
        proj = _make_project(tmp, "proj")
        proposer_daemon.register_project(proj, home=home, clock=lambda: 50.0)
        archived = {proj}
        steps = []

        def runner(cmd, **_kwargs):
            if cmd[0] == "git":
                return _Proc(0, "abc123\n" if "rev-parse" in cmd else "")
            steps.append(cmd[cmd.index("--project") + 1])
            return _Proc(0, json.dumps({"state": "scouting", "detail": "chunk"}) + "\n")

        daemon = _daemon(tmp, env, runner=runner, clock=lambda: 400.0, state={"proposals": []},
                         archived_roots=lambda: set(archived))
        daemon.tick()
        assert steps == [], steps
        assert proposer_daemon.get_status(home=home)["project"] is None
        assert daemon._pick_root(proposer_daemon.load_projects(home))[0] is None

        archived.discard(proj)
        daemon.tick()
        assert steps == [proj], steps
        assert proposer_daemon.get_status(home=home)["project"] == proj


def test_drive_default_auto_and_status_field():
    with tempfile.TemporaryDirectory() as tmp:
        home, env = _home(tmp)
        assert proposer_daemon.get_drive() == "auto"
        assert proposer_daemon.get_drive(home=home) == "auto"
        st = proposer_daemon.get_status(home=home)
        assert st["drive"] == "auto", st
        for key in ("state", "project", "mode", "last", "updated", "daemon", "projects", "project_count"):
            assert key in st, (key, st)
        proposer_daemon.set_drive("manual", home=home)
        assert proposer_daemon.get_drive(home=home) == "manual"
        assert proposer_daemon.get_status(home=home)["drive"] == "manual"
        assert proposer_daemon.get_status(env=env)["drive"] == "manual"
        proposer_daemon.set_drive("auto", home=home)
        assert proposer_daemon.get_drive() == "auto"
        assert proposer_daemon.get_status(home=home)["drive"] == "auto"


TESTS = [
    test_sync_inbox_copies_score_fields,
    test_pass_appends_profile_line,
    test_manual_drive_stops_picks,
    test_archived_project_skipped_until_unarchived,
    test_drive_default_auto_and_status_field,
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
