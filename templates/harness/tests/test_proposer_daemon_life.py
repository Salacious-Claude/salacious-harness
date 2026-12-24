#!/usr/bin/env python3
"""Lifecycle tests for proposer_daemon: lock, takeover, dropped project,
preempted review retry, CPU busy skip. Run directly."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import scratch_tmp  # noqa: F401,E402  sets HX_PROPOSER_HOME to a temp dir and HX_TEST_RUN=1 for every test
import proposer_daemon  # noqa: E402

FAKE_REVIEW_MODEL = "fake-review-model:27b"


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


def _read_log(home):
    p = Path(home) / proposer_daemon.LOG_FILE
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _is_git(cmd):
    return bool(cmd) and cmd[0] == "git"


def _phase(cmd):
    return cmd[cmd.index("--phase") + 1] if "--phase" in cmd else None


class _Fakes:
    """Records every call to the injected runner, spawn, http_post and scout."""

    def __init__(self, tmp, *, cpu=5.0, proposals=None, child_reply=None):
        self.cpu = [cpu]
        self.proposals = proposals if proposals is not None else []
        self.child_reply = child_reply or (lambda cmd: _Proc(0, json.dumps({"state": "scouting", "detail": "ok"}) + "\n"))
        self.runner_calls = []
        self.child_cmds = []
        self.spawns = []
        self.posts = []
        self.scout_made = []
        self.sleeps = []
        self.fake_scout = Path(tmp) / "fake_code_scout.py"
        self.fake_scout.write_text("# fake\n", encoding="utf-8")

    def runner(self, cmd, **_kwargs):
        self.runner_calls.append(list(cmd))
        if _is_git(cmd):
            return _Proc(0, "abc123\n" if "rev-parse" in cmd else "")
        self.child_cmds.append(list(cmd))
        return self.child_reply(cmd)

    def spawn(self, cmd, log_path=None, env=None):
        self.spawns.append((cmd, log_path, env))

    def http_post(self, url, payload):
        self.posts.append((url, payload))

    def scout_factory(self, root, mode="bugfix"):
        self.scout_made.append((root, mode))
        fakes = self

        class _Scout:
            def snapshot(self):
                return {"proposals": [dict(p) for p in fakes.proposals]}

            def decide(self, proposal_id, decision, revision):
                return 1

        return _Scout()

    def daemon(self, home, version="1.0.10", clock=None):
        return proposer_daemon.ProposerDaemon(
            version,
            home=home,
            env={proposer_daemon.ENV_HOME: str(home)},
            clock=clock or (lambda: 500.0),
            sleep=lambda s: self.sleeps.append(s),
            runner=self.runner,
            spawn=self.spawn,
            http_post=self.http_post,
            cpu_sampler=lambda: self.cpu[0],
            proposer_enabled=lambda: True,
            spend_tripped=lambda: False,
            disk_tripped=lambda: False,
            scout_factory=self.scout_factory,
            scout_locator=lambda _r: self.fake_scout,
            review_model=FAKE_REVIEW_MODEL,
            which=lambda _x: None,
        )


def _count_ticks(daemon):
    states = []
    orig = daemon.tick

    def _tick():
        res = orig()
        states.append(res.get("state") if isinstance(res, dict) else res)
        return res

    daemon.tick = _tick
    return states


def _run(daemon, **kwargs):
    """daemon.run() installs SIGTERM/SIGINT handlers; restore them afterwards."""
    saved = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    try:
        return daemon.run(**kwargs)
    finally:
        signal.signal(signal.SIGTERM, saved[0])
        signal.signal(signal.SIGINT, saved[1])


def test_lock_held_returns_zero_and_free_lock_writes_daemon_json():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        proj = _make_project(tmp, "proj")
        proposer_daemon.register_project(proj, home=home, clock=lambda: 100.0)
        fakes = _Fakes(tmp)
        lock_path = home / proposer_daemon.DAEMON_LOCK

        holder = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            daemon = fakes.daemon(home)
            ticks = _count_ticks(daemon)
            assert _run(daemon) == 0
            assert ticks == [], ticks
            assert fakes.runner_calls == [], fakes.runner_calls
            assert fakes.scout_made == [], fakes.scout_made
            assert "daemon lock already held" in _read_log(home), _read_log(home)
            assert not (home / proposer_daemon.DAEMON_JSON).exists()
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            holder.close()

        daemon = fakes.daemon(home, clock=lambda: 777.0)
        ticks = _count_ticks(daemon)
        assert _run(daemon, max_ticks=1) == 0
        assert len(ticks) == 1, ticks
        info = json.loads((home / proposer_daemon.DAEMON_JSON).read_text(encoding="utf-8"))
        assert set(["pid", "version", "started"]) <= set(info.keys()), info
        assert info["pid"] == os.getpid(), info
        assert info["version"] == "1.0.10", info
        assert info["started"] == 777.0, info

        probe = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
        finally:
            probe.close()


def test_takeover_higher_version_stops_and_stale_takeover_cleared():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        fakes = _Fakes(tmp)
        takeover = home / proposer_daemon.TAKEOVER_FILE

        takeover.write_text(json.dumps({"version": "1.0.20", "requested": 1.0}), encoding="utf-8")
        daemon = fakes.daemon(home, version="1.0.10")
        assert daemon.tick()["state"] == "takeover"
        assert fakes.runner_calls == [], fakes.runner_calls

        daemon = fakes.daemon(home, version="1.0.10")
        ticks = _count_ticks(daemon)
        assert _run(daemon, max_ticks=5) == 0
        assert ticks == ["takeover"], ticks
        assert takeover.exists(), "higher-version takeover must not be cleared"
        assert "takeover requested" in _read_log(home), _read_log(home)

        for stale in ("1.0.10", "1.0.5"):
            takeover.write_text(json.dumps({"version": stale, "requested": 1.0}), encoding="utf-8")
            daemon = fakes.daemon(home, version="1.0.10")
            ticks = _count_ticks(daemon)
            assert _run(daemon, max_ticks=3) == 0
            assert not takeover.exists(), "stale takeover %s not cleared" % stale
            assert len(ticks) == 3, (stale, ticks)
            assert "takeover" not in ticks, (stale, ticks)


def test_dropped_project_removed_from_registry():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        proj_keep = _make_project(tmp, "proj_keep")
        proj_drop = _make_project(tmp, "proj_drop")
        proposer_daemon.register_project(proj_keep, home=home, clock=lambda: 100.0)
        proposer_daemon.register_project(proj_drop, home=home, clock=lambda: 101.0)
        assert set(proposer_daemon.load_projects(home)) == {proj_keep, proj_drop}

        shutil.rmtree(Path(proj_drop) / ".claude" / "harness")
        fakes = _Fakes(tmp)
        daemon = fakes.daemon(home)
        daemon.tick()

        projects = proposer_daemon.load_projects(home)
        assert proj_drop not in projects, projects
        assert proj_keep in projects, projects
        log = _read_log(home)
        dropped_lines = [l for l in log.splitlines() if "dropped registry root" in l]
        assert len(dropped_lines) == 1, log
        assert proj_drop in dropped_lines[0], dropped_lines
        assert proj_keep not in dropped_lines[0], dropped_lines


def _preempted_case(make_reply):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        proj = _make_project(tmp, "proj")
        proposer_daemon.register_project(proj, home=home, clock=lambda: 100.0)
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
        review_roots = []

        def reply(cmd):
            assert _phase(cmd) == "review", cmd
            review_roots.append(cmd[cmd.index("--project") + 1])
            if len(review_roots) == 1:
                return make_reply()
            proposals[0]["status"] = "rejected"
            return _Proc(0, json.dumps({"state": "reviewing", "detail": "Reviewed 1 candidates"}) + "\n")

        fakes = _Fakes(tmp, proposals=proposals, child_reply=reply)
        now = [1000.0]

        def clock():
            return now[0]

        daemon = fakes.daemon(home, clock=clock)

        st1 = daemon.tick()
        assert st1["state"] == "yield_gpu", st1
        assert review_roots == [proj], review_roots
        assert fakes.posts == [(proposer_daemon.OLLAMA_GENERATE_URL, {"model": FAKE_REVIEW_MODEL, "keep_alive": 0})], fakes.posts
        entry = proposer_daemon.load_projects(home)[proj]
        assert entry["last_pass"] is None, entry
        assert entry["mode_next"] == "bugfix", entry

        now[0] = 2000.0
        st2 = daemon.tick()
        assert st2["state"] == "running", st2
        assert review_roots == [proj, proj], review_roots
        assert len(fakes.posts) == 1, fakes.posts
        entry = proposer_daemon.load_projects(home)[proj]
        assert entry["last_pass"] == 2000.0, entry
        assert entry["mode_next"] == "consolidate", entry


def test_preempted_review_retries_next_tick():
    _preempted_case(lambda: _Proc(0, json.dumps({"state": "preempted", "detail": "Review preempted (SIGTERM)"}) + "\n"))
    _preempted_case(lambda: _Proc(3, "", "gpu run failed"))


def test_cpu_busy_skips_child_and_honours_config_override():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home_default"
        proj = _make_project(tmp, "proj_default")
        proposer_daemon.register_project(proj, home=home, clock=lambda: 100.0)
        fakes = _Fakes(tmp, cpu=75.0)
        daemon = fakes.daemon(home)

        st = daemon.tick()
        assert st["state"] == "yield_cpu", st
        assert fakes.child_cmds == [], fakes.child_cmds
        assert fakes.scout_made == [], fakes.scout_made
        assert proposer_daemon.load_projects(home)[proj]["last_pass"] is None

        home2 = Path(tmp) / "home_override"
        proj2 = _make_project(tmp, "proj_override", config={"proposer": {"cpu_busy_pct": 30}})
        proposer_daemon.register_project(proj2, home=home2, clock=lambda: 100.0)
        fakes2 = _Fakes(tmp, cpu=45.0)
        daemon2 = fakes2.daemon(home2)

        st = daemon2.tick()
        assert st["state"] == "yield_cpu", st
        assert fakes2.child_cmds == [], fakes2.child_cmds
        assert proposer_daemon.load_projects(home2)[proj2]["last_pass"] is None

        fakes2.cpu[0] = 20.0
        st = daemon2.tick()
        assert st["state"] == "running", st
        assert len(fakes2.child_cmds) == 1, fakes2.child_cmds
        assert _phase(fakes2.child_cmds[0]) == "scout", fakes2.child_cmds[0]
        assert fakes2.child_cmds[0][fakes2.child_cmds[0].index("--project") + 1] == proj2
        assert proposer_daemon.load_projects(home2)[proj2]["last_pass"] == 500.0


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_sigterm_ends_child_and_daemon():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        proj = _make_project(tmp, "proj")
        proposer_daemon.register_project(proj, home=home, clock=lambda: 100.0)
        fakes = _Fakes(tmp)
        pid_file = Path(tmp) / "child.pid"
        fakes.fake_scout.write_text(
            "import os, time\n"
            "if __name__ == '__main__':\n"
            "    p = %r\n"
            "    with open(p + '.tmp', 'w') as fh:\n"
            "        fh.write(str(os.getpid()))\n"
            "    os.replace(p + '.tmp', p)\n"
            "    time.sleep(120)\n" % str(pid_file),
            encoding="utf-8")
        daemon = fakes.daemon(home)
        daemon.runner = subprocess.run          # default runner: real child in its own process group
        faults = []
        daemon.report_fault = lambda *a, **k: faults.append(a)
        fired = []

        def _fire():
            deadline = time.monotonic() + 30
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.3)
            fired.append(time.monotonic())
            os.kill(os.getpid(), signal.SIGTERM)

        th = threading.Thread(target=_fire, daemon=True)
        th.start()
        assert _run(daemon, max_ticks=3) == 0
        ended = time.monotonic()
        th.join(5)
        assert fired, "SIGTERM was never sent (child did not start)"
        assert ended - fired[0] < 5.0, ended - fired[0]
        child_pid = int(pid_file.read_text(encoding="utf-8"))
        assert not _pid_alive(child_pid), child_pid
        assert daemon._child is None
        st = json.loads((home / proposer_daemon.STATUS_JSON).read_text(encoding="utf-8"))
        assert st["state"] == "stopped", st
        assert st["last"] == "stopped by owner/console", st
        assert proposer_daemon._lock_is_free(home)
        assert faults == [], faults
        assert fakes.posts == [], fakes.posts


def test_stop_no_daemon():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        res = proposer_daemon.stop(home=home)
        assert res == {"stopped": True, "pid": None, "was_running": False}, res
        assert res["was_running"] is False and res["stopped"] is True, res


def test_stop_stale_pid_signals_nothing():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        (home / proposer_daemon.DAEMON_JSON).write_text(
            json.dumps({"pid": os.getpid(), "version": "1.0.10", "started": 1.0}), encoding="utf-8")
        (home / proposer_daemon.DAEMON_LOCK).write_text("", encoding="utf-8")
        sent = []
        saved = (os.kill, os.killpg)
        os.kill = lambda pid, sig: sent.append(("kill", pid, sig))
        os.killpg = lambda pid, sig: sent.append(("killpg", pid, sig))
        try:
            res = proposer_daemon.stop(home=home, timeout=1)
        finally:
            os.kill, os.killpg = saved
        assert sent == [], sent
        assert res == {"stopped": True, "pid": None, "was_running": False}, res


TESTS = [
    test_lock_held_returns_zero_and_free_lock_writes_daemon_json,
    test_takeover_higher_version_stops_and_stale_takeover_cleared,
    test_dropped_project_removed_from_registry,
    test_preempted_review_retries_next_tick,
    test_cpu_busy_skips_child_and_honours_config_override,
    test_sigterm_ends_child_and_daemon,
    test_stop_no_daemon,
    test_stop_stale_pid_signals_nothing,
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
