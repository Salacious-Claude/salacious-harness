#!/usr/bin/env python3
"""Tests for proposer_daemon (always-on Proposer yield daemon). Run directly."""
import fcntl
import json
from pathlib import Path
import sys
import tempfile
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import scratch_tmp  # noqa: F401,E402  sets HX_PROPOSER_HOME to a temp dir and HX_TEST_RUN=1 for every test
import proposer_daemon  # noqa: E402
import proposer_inbox  # noqa: E402


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _make_project(base, name, *, with_harness=True, config=None):
    p = Path(base) / name
    p.mkdir(parents=True, exist_ok=True)
    if with_harness:
        h = p / ".claude" / "harness"
        h.mkdir(parents=True, exist_ok=True)
        if config is not None:
            (h / "config.json").write_text(json.dumps(config), encoding="utf-8")
    return str(p.resolve())


def _write_source(proj, rel, count, marks=None):
    """Write a source file of count lines; marks maps a 1-based line to its text."""
    marks = marks or {}
    target = Path(proj) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "".join(marks.get(n, "x%d = %d" % (n, n)) + "\n" for n in range(1, count + 1)),
        encoding="utf-8",
    )


def _read_status(home):
    return json.loads((Path(home) / proposer_daemon.STATUS_JSON).read_text(encoding="utf-8"))


def test_rotation_mode_alternation_and_change_gating():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        env = {proposer_daemon.ENV_HOME: str(home)}
        proj_a = _make_project(tmp, "proj_a")
        proj_b = _make_project(tmp, "proj_b")
        proj_gone = _make_project(tmp, "proj_gone", with_harness=False)
        fake_scout = Path(tmp) / "fake_code_scout.py"
        fake_scout.write_text("# fake\n", encoding="utf-8")

        def _seed(projects):
            projects[proj_a] = {"registered": 1.0, "last_pass": 200.0, "sig": None, "mode_next": "bugfix", "written_back": []}
            projects[proj_b] = {"registered": 2.0, "last_pass": 100.0, "sig": None, "mode_next": "bugfix", "written_back": []}
            projects[proj_gone] = {"registered": 3.0, "last_pass": 50.0, "sig": None, "mode_next": "bugfix", "written_back": []}

        proposer_daemon.update_projects(home, _seed)

        now = [1000.0]

        def clock():
            now[0] += 10.0
            return now[0]

        git_state = {proj_a: ("headA", ""), proj_b: ("headB", "")}
        steps = []

        def runner(cmd, **_kwargs):
            if cmd[0] == "git":
                root = cmd[2]
                head, status_out = git_state[root]
                if "rev-parse" in cmd:
                    return _Proc(0, head + "\n")
                return _Proc(0, status_out)
            root = cmd[cmd.index("--project") + 1]
            mode = cmd[cmd.index("--mode") + 1]
            steps.append((root, mode))
            if root == proj_a and sum(1 for r, _ in steps if r == proj_a) == 1:
                return _Proc(0, json.dumps({"state": "idle", "detail": "No eligible code"}) + "\n")
            return _Proc(0, json.dumps({"state": "scouting", "detail": "chunk"}) + "\n")

        class _EmptyScout:
            def snapshot(self):
                return {"proposals": []}

        daemon = proposer_daemon.ProposerDaemon(
            "1.0.0",
            env=env,
            clock=clock,
            sleep=lambda _s: None,
            runner=runner,
            cpu_sampler=lambda: 10.0,
            proposer_enabled=lambda: True,
            spend_tripped=lambda: False,
            disk_tripped=lambda: False,
            scout_factory=lambda _r, mode="bugfix": _EmptyScout(),
            scout_locator=lambda _r: fake_scout,
            which=lambda _x: None,
        )

        daemon.tick()  # drops proj_gone; picks proj_b (oldest last_pass=100), bugfix
        projects_after_1 = proposer_daemon.load_projects(home)
        assert proj_gone not in projects_after_1, projects_after_1
        assert proj_gone in (home / proposer_daemon.LOG_FILE).read_text(encoding="utf-8")

        daemon.tick()  # picks proj_a (last_pass=200), bugfix -> full pass stores sig
        assert proposer_daemon.load_projects(home)[proj_a]["sig"] is not None

        daemon.tick()  # picks proj_b (older than proj_a's new pass), consolidate
        daemon.tick()  # proj_a is older but unchanged after full pass -> skipped; picks proj_b, bugfix

        git_state[proj_a] = ("headA", " M changed.py\n")
        daemon.tick()  # proj_a changed -> picked again, consolidate

        expected = [
            (proj_b, "bugfix"),
            (proj_a, "bugfix"),
            (proj_b, "consolidate"),
            (proj_b, "bugfix"),
            (proj_a, "consolidate"),
        ]
        assert steps == expected, (steps, expected)
        assert all(m in ("bugfix", "consolidate") and m != "design" for _, m in steps), steps


def test_gates_block_step():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        env = {proposer_daemon.ENV_HOME: str(home)}
        proj = _make_project(tmp, "proj", config={"proposer": {"cpu_busy_pct": 50}})
        proposer_daemon.register_project(proj, home=home, clock=lambda: 100.0)
        fake_scout = Path(tmp) / "fake_code_scout.py"
        fake_scout.write_text("# fake\n", encoding="utf-8")

        enabled = [True]
        spend = [False]
        disk = [False]
        cpu = [10.0]
        reply = [{"state": "scouting", "detail": "ok"}]
        sleeps = []
        step_cmds = []

        def runner(cmd, **_kwargs):
            if cmd[0] == "git":
                return _Proc(0, "abc123\n" if "rev-parse" in cmd else "")
            step_cmds.append(cmd)
            return _Proc(0, json.dumps(reply[0]) + "\n")

        class _EmptyScout:
            def snapshot(self):
                return {"proposals": []}

        daemon = proposer_daemon.ProposerDaemon(
            "1.0.0",
            env=env,
            clock=lambda: 200.0,
            sleep=lambda s: sleeps.append(s),
            runner=runner,
            cpu_sampler=lambda: cpu[0],
            proposer_enabled=lambda: enabled[0],
            spend_tripped=lambda: spend[0],
            disk_tripped=lambda: disk[0],
            scout_factory=lambda _r, mode="bugfix": _EmptyScout(),
            scout_locator=lambda _r: fake_scout,
            which=lambda _x: None,
        )

        cpu[0] = 75.0
        assert daemon.tick()["state"] == "yield_cpu"
        assert _read_status(home)["state"] == "yield_cpu"
        assert step_cmds == [] and sleeps[-1] == 30

        cpu[0] = 10.0
        enabled[0] = False
        assert daemon.tick()["state"] == "off"
        assert _read_status(home)["state"] == "off"
        assert step_cmds == [] and sleeps[-1] == 60

        enabled[0] = True
        spend[0] = True
        assert daemon.tick()["state"] == "tripped"
        assert _read_status(home)["state"] == "tripped"
        assert step_cmds == [] and sleeps[-1] == 60

        spend[0] = False
        disk[0] = True
        assert daemon.tick()["state"] == "tripped"
        assert _read_status(home)["state"] == "tripped"
        assert step_cmds == [] and sleeps[-1] == 60

        disk[0] = False
        reply[0] = {"state": "waiting_ollama", "detail": "Ollama not reachable"}
        assert daemon.tick()["state"] == "no_model"
        assert _read_status(home)["state"] == "no_model"
        assert len(step_cmds) == 1 and sleeps[-1] == 600

        reply[0] = {"state": "error", "detail": "model 'qwen' not found"}
        assert daemon.tick()["state"] == "no_model"
        assert _read_status(home)["state"] == "no_model"
        assert len(step_cmds) == 2 and sleeps[-1] == 600


def test_preempted_review_unloads_model_and_retries():
    real_scout_path = HERE.parents[1] / "console" / "code_scout.py"
    cs_mod = proposer_daemon.load_code_scout(real_scout_path)
    assert cs_mod is not None and hasattr(cs_mod, "REVIEW_MODEL")

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        env = {proposer_daemon.ENV_HOME: str(home)}
        proj = _make_project(tmp, "proj")
        proposer_daemon.register_project(proj, home=home, clock=lambda: 100.0)
        _write_source(proj, "src/worker.py", 60)

        proposals = [{
            "id": "cand1",
            "title": "Race condition",
            "kind": "fix",
            "paths": ["src/worker.py"],
            "lines": "40-52",
            "status": "candidate",
            "owner": {"decision": None, "at": None},
            "mode": "bugfix",
        }]
        review_cmds = []
        posts = []

        def runner(cmd, **_kwargs):
            if cmd[0] == "git":
                return _Proc(0, "abc123\n" if "rev-parse" in cmd else "")
            assert "--phase" in cmd and cmd[cmd.index("--phase") + 1] == "review", cmd
            review_cmds.append(cmd)
            if len(review_cmds) == 1:
                return _Proc(0, json.dumps({"state": "preempted", "detail": "Review preempted (SIGTERM)"}) + "\n")
            proposals[0]["status"] = "kept"
            return _Proc(0, json.dumps({"state": "reviewing", "detail": "Reviewed 1 candidates"}) + "\n")

        class _CandScout:
            def snapshot(self):
                return {"proposals": [dict(p) for p in proposals]}

        daemon = proposer_daemon.ProposerDaemon(
            "1.0.0",
            env=env,
            clock=lambda: 300.0,
            sleep=lambda _s: None,
            runner=runner,
            http_post=lambda url, payload: posts.append((url, payload)),
            cpu_sampler=lambda: 5.0,
            proposer_enabled=lambda: True,
            spend_tripped=lambda: False,
            disk_tripped=lambda: False,
            scout_factory=lambda _r, mode="bugfix": _CandScout(),
            scout_locator=lambda _r: real_scout_path,
        )

        st1 = daemon.tick()
        assert st1["state"] == "yield_gpu", st1
        assert _read_status(home)["state"] == "yield_gpu"
        assert len(review_cmds) == 1
        assert review_cmds[0][:4] == [str(Path(proj) / "hx"), "gpu", "run", "--yield"], review_cmds[0]
        assert len(posts) == 1, posts
        assert "127.0.0.1:11434/api/generate" in posts[0][0], posts[0]
        assert posts[0][1] == {"model": cs_mod.REVIEW_MODEL, "keep_alive": 0}, posts[0]

        st2 = daemon.tick()
        assert st2["state"] == "running", st2
        assert len(review_cmds) == 2, review_cmds
        assert len(posts) == 1, posts
        assert [i["id"] for i in proposer_inbox.open(proj)] == ["cand1"]


def test_inbox_add_and_writeback_once():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        env = {proposer_daemon.ENV_HOME: str(home)}
        proj = _make_project(tmp, "proj")
        proposer_daemon.register_project(proj, home=home, clock=lambda: 100.0)
        fake_scout = Path(tmp) / "fake_code_scout.py"
        fake_scout.write_text("# fake\n", encoding="utf-8")
        _write_source(proj, "src/app.py", 30)

        kept_prop = {
            "id": "p1",
            "title": "Null deref",
            "kind": "fix",
            "paths": ["src/app.py"],
            "lines": "12-18",
            "status": "kept",
            "owner": {"decision": None, "at": None},
            "mode": "bugfix",
        }
        decisions = []

        class _FakeScout:
            def __init__(self, mode):
                self.mode = mode

            def snapshot(self):
                return {"proposals": [dict(kept_prop)]}

            def decide(self, proposal_id, decision, revision):
                decisions.append((self.mode, proposal_id, decision, revision))
                return 1

        def runner(cmd, **_kwargs):
            if cmd[0] == "git":
                return _Proc(0, "abc123\n" if "rev-parse" in cmd else "")
            return _Proc(0, json.dumps({"state": "scouting", "detail": "ok"}) + "\n")

        daemon = proposer_daemon.ProposerDaemon(
            "1.0.0",
            env=env,
            clock=lambda: 400.0,
            sleep=lambda _s: None,
            runner=runner,
            cpu_sampler=lambda: 5.0,
            proposer_enabled=lambda: True,
            spend_tripped=lambda: False,
            disk_tripped=lambda: False,
            scout_factory=lambda _r, mode="bugfix": _FakeScout(mode),
            scout_locator=lambda _r: fake_scout,
            which=lambda _x: None,
        )

        daemon.tick()
        daemon.tick()
        open_items = proposer_inbox.open(proj)
        assert [i["id"] for i in open_items] == ["p1"], open_items
        raw_lines = [l for l in proposer_inbox.path(proj).read_text(encoding="utf-8").splitlines() if l.strip()]
        assert len(raw_lines) == 1, raw_lines

        proposer_inbox.done(proj, "p1", "fixed in route run")
        daemon.tick()
        daemon.tick()

        assert decisions == [("bugfix", "p1", "agreed", 10**9)], decisions
        written = proposer_daemon.load_projects(home)[proj]["written_back"]
        assert written == ["p1"], written


def _sync_fixture(tmp):
    """Return (daemon, root, snapshot): one kept proposal at a bad line, one at a good line."""
    root = _make_project(tmp, "proj")
    _write_source(root, "src/app.py", 30, {12: "result = load_account(user)"})
    daemon = proposer_daemon.ProposerDaemon(
        "1.0.0", env={proposer_daemon.ENV_HOME: str(Path(tmp) / "home")})

    def _kept(fid, lines):
        return {
            "id": fid,
            "title": "Unchecked account",
            "kind": "fix",
            "paths": ["src/app.py"],
            "lines": lines,
            "status": "kept",
            "owner": {"decision": None, "at": None},
            "mode": "bugfix",
            "review_evidence": "load_account",
        }

    return daemon, root, {"proposals": [_kept("bad", "900-905"), _kept("good", "12-14")]}


def test_sync_inbox_rejects_bad_line_adds_good():
    with tempfile.TemporaryDirectory() as tmp:
        daemon, root, snapshot = _sync_fixture(tmp)
        daemon._sync_inbox(root, "bugfix", snapshot)

        events = [json.loads(l) for l in proposer_inbox.path(root).read_text(encoding="utf-8").splitlines()]
        assert [(e["ev"], e["id"]) for e in events] == [("reject", "bad"), ("add", "good")], events
        assert events[0]["why"] == "line missing", events[0]
        open_ids = [i["id"] for i in proposer_inbox.open(root)]
        assert "bad" not in open_ids, open_ids
        assert "good" in open_ids, open_ids
        assert daemon._item_modes == {(root, "good"): "bugfix"}, daemon._item_modes


def test_sync_inbox_second_sync_no_reverify_or_duplicate():
    with tempfile.TemporaryDirectory() as tmp:
        daemon, root, snapshot = _sync_fixture(tmp)
        calls = []
        real_verify = proposer_inbox.verify

        def counting_verify(*args, **kwargs):
            calls.append(args[1]["id"])
            return real_verify(*args, **kwargs)

        proposer_inbox.verify = counting_verify
        try:
            daemon._sync_inbox(root, "bugfix", snapshot)
            assert calls == ["bad", "good"], calls
            del calls[:]
            daemon._item_modes.clear()
            daemon._sync_inbox(root, "bugfix", snapshot)
            assert calls == [], calls
        finally:
            proposer_inbox.verify = real_verify

        assert daemon._item_modes == {(root, "good"): "bugfix"}, daemon._item_modes
        assert [i["id"] for i in proposer_inbox.open(root)] == ["good"], proposer_inbox.open(root)
        raw_lines = proposer_inbox.path(root).read_text(encoding="utf-8").splitlines()
        assert len(raw_lines) == 2, raw_lines


def test_ensure_spawn_running_takeover():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        env = {proposer_daemon.ENV_HOME: str(home)}
        proj = _make_project(tmp, "proj")

        now = [100.0]

        def clock():
            return now[0]

        def fake_sleep(dt):
            now[0] += dt

        spawns = []

        def fake_spawn(cmd, log_path=None, env=None):
            spawns.append((cmd, log_path, env))

        r1 = proposer_daemon.ensure(proj, "1.0.10", home=home, clock=clock, sleep=fake_sleep, spawn=fake_spawn, env=env)
        assert r1 == "started", r1
        assert len(spawns) == 1, spawns
        assert "run" in spawns[0][0] and "--version" in spawns[0][0] and "1.0.10" in spawns[0][0], spawns[0][0]
        assert proj in proposer_daemon.load_projects(home)

        lock_fh = open(home / proposer_daemon.DAEMON_LOCK, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            (home / proposer_daemon.DAEMON_JSON).write_text(
                json.dumps({"pid": 99999, "version": "1.0.10", "started": 100.0}),
                encoding="utf-8",
            )

            r2 = proposer_daemon.ensure(proj, "1.0.10", home=home, clock=clock, sleep=fake_sleep, spawn=fake_spawn, env=env)
            assert r2 == "running", r2
            assert len(spawns) == 1, spawns
            assert not (home / proposer_daemon.TAKEOVER_FILE).exists()

            r3 = proposer_daemon.ensure(proj, "1.0.20", home=home, clock=clock, sleep=fake_sleep, spawn=fake_spawn, env=env)
            assert r3 == "takeover", r3
            assert (home / proposer_daemon.TAKEOVER_FILE).exists()
            assert len(spawns) == 2, spawns
            assert "1.0.20" in spawns[1][0], spawns[1][0]
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()


def test_register_normalizes_dot_claude_root():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        proj = _make_project(tmp, "proj")
        proposer_daemon.register_project(str(Path(proj) / ".claude"), home=home, clock=lambda: 1.0)
        keys = list(proposer_daemon.load_projects(home))
        assert keys == [str(Path(proj).resolve())], keys


TESTS = [
    test_register_normalizes_dot_claude_root,
    test_rotation_mode_alternation_and_change_gating,
    test_gates_block_step,
    test_preempted_review_unloads_model_and_retries,
    test_inbox_add_and_writeback_once,
    test_sync_inbox_rejects_bad_line_adds_good,
    test_sync_inbox_second_sync_no_reverify_or_duplicate,
    test_ensure_spawn_running_takeover,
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
