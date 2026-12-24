#!/usr/bin/env python3
"""Tests for the proposer daemon's self-report (report_fault, the five fault classes, the opt-in filer)
and for the test isolation of the proposer home. Run directly. No test starts a model or a real filer."""
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import traceback
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import scratch_tmp  # noqa: F401,E402  sets HX_PROPOSER_HOME to a temp dir and HX_TEST_RUN=1
import proposer_daemon  # noqa: E402
import proposer_inbox  # noqa: E402

KEY_RE = r"^proposer:%s:[0-9a-f]{12}$"


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _make_project(base, name):
    p = Path(base) / name
    (p / ".claude" / "harness").mkdir(parents=True, exist_ok=True)
    return str(p.resolve())


def _read_log(home):
    p = Path(home) / proposer_daemon.LOG_FILE
    return p.read_text(encoding="utf-8") if p.exists() else ""


class _Fakes:
    """Injected filer, runner, spawn, http_post, clock, sleep and scout; records every call."""

    def __init__(self, tmp, *, cpu=5.0, proposals=None, child_reply=None, filer_error=None, decide_error=None):
        self.now = [1000.0]
        self.cpu = [cpu]
        self.proposals = proposals if proposals is not None else []
        self.child_reply = child_reply or (lambda cmd: _Proc(0, json.dumps({"state": "scouting", "detail": "ok"}) + "\n"))
        self.filer_error = filer_error
        self.decide_error = decide_error
        self.filed = []
        self.child_cmds = []
        self.spawns = []
        self.posts = []
        self.sleeps = []
        self.scout_path = Path(tmp) / "fake_code_scout.py"
        self.scout_path.write_text("# fake\n", encoding="utf-8")
        self.locator = lambda _r: self.scout_path

    def filer(self, title, detail, key):
        if self.filer_error is not None:
            raise self.filer_error
        self.filed.append((title, detail, key))

    def runner(self, cmd, **_kwargs):
        if cmd and cmd[0] == "git":
            return _Proc(0, "abc123\n" if "rev-parse" in cmd else "")
        self.child_cmds.append(list(cmd))
        return self.child_reply(cmd)

    def scout_factory(self, root, mode="bugfix"):
        fakes = self

        class _Scout:
            def snapshot(self):
                return {"proposals": [dict(p) for p in fakes.proposals]}

            def decide(self, proposal_id, decision, revision):
                if fakes.decide_error is not None:
                    raise fakes.decide_error
                return 1

        return _Scout()

    def daemon(self, home, with_filer=True):
        return proposer_daemon.ProposerDaemon(
            "1.0.10",
            home=home,
            env={proposer_daemon.ENV_HOME: str(home)},
            clock=lambda: self.now[0],
            sleep=lambda s: self.sleeps.append(s),
            runner=self.runner,
            spawn=lambda cmd, log_path=None, env=None: self.spawns.append(cmd),
            http_post=lambda url, payload: self.posts.append((url, payload)),
            cpu_sampler=lambda: self.cpu[0],
            proposer_enabled=lambda: True,
            spend_tripped=lambda: False,
            disk_tripped=lambda: False,
            scout_factory=self.scout_factory,
            scout_locator=lambda r: self.locator(r),
            review_model="fake-review-model:27b",
            which=lambda _x: None,
            filer=self.filer if with_filer else None,
        )

    def classes(self):
        return [key.split(":")[1] for _t, _d, key in self.filed]


def _run(daemon, **kwargs):
    """daemon.run() installs SIGTERM/SIGINT handlers; restore them afterwards."""
    saved = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    try:
        return daemon.run(**kwargs)
    finally:
        signal.signal(signal.SIGTERM, saved[0])
        signal.signal(signal.SIGINT, saved[1])


def _setup(tmp, name, **kwargs):
    home = Path(tmp) / ("home_" + name)
    proj = _make_project(tmp, "proj_" + name)
    proposer_daemon.register_project(proj, home=home, clock=lambda: 100.0)
    fakes = _Fakes(tmp, **kwargs)
    return home, proj, fakes, fakes.daemon(home)


def _candidate():
    return {"id": "cand1", "title": "Race", "kind": "fix", "paths": ["src/w.py"], "lines": "40-52",
            "status": "candidate", "owner": {"decision": None, "at": None}, "mode": "bugfix"}


def test_each_fault_class_files_once():
    with tempfile.TemporaryDirectory() as tmp:
        # exception: the run loop wraps tick(): log, file once, sleep, keep running
        home, proj, fakes, daemon = _setup(tmp, "exc")
        (home / proposer_daemon.LOG_FILE).write_text("".join("old %d %s\n" % (i, "x" * 500) for i in range(30)), encoding="utf-8")
        calls = []

        def boom():
            calls.append(1)
            raise ValueError("bad tick %d" % len(calls))

        daemon.tick = boom
        assert _run(daemon, max_ticks=3) == 0
        assert len(calls) == 3, calls
        assert fakes.sleeps == [60, 60, 60], fakes.sleeps
        assert len(fakes.filed) == 1, fakes.filed
        title, detail, key = fakes.filed[0]
        assert re.match(KEY_RE % "exception", key), key
        assert "ValueError" in title, title
        assert "class: exception" in detail and "daemon version: 1.0.10" in detail, detail
        assert "project root: " in detail and "mode: " in detail and "ValueError: bad tick 1" in detail, detail
        assert len(detail.encode("utf-8")) <= 4096, len(detail.encode("utf-8"))
        assert "old 9 " not in detail, "only the last 20 log lines belong in the detail"
        assert "tick exception: ValueError" in _read_log(home)

        # child_crash (scout rc != 0), then stuck after 30 min of repeated child_crash
        home, proj, fakes, daemon = _setup(tmp, "crash", child_reply=lambda cmd: _Proc(2, "", "Traceback\nKeyError: 'x 12'\n"))
        assert daemon.tick()["state"] == "running"
        assert daemon.tick()["state"] == "running"
        assert fakes.classes() == ["child_crash"], fakes.filed
        assert "scout child rc=2" in fakes.filed[0][1] and "project root: %s" % proj in fakes.filed[0][1], fakes.filed[0][1]
        assert "mode: bugfix" in fakes.filed[0][1] or "mode: consolidate" in fakes.filed[0][1], fakes.filed[0][1]
        fakes.now[0] += 30 * 60
        daemon.tick()
        daemon.tick()
        assert fakes.classes() == ["child_crash", "stuck"], fakes.filed
        assert "child_crash" in fakes.filed[1][0], fakes.filed[1]

        # child_crash (review rc != 0, not preempted): filed once, yield_gpu handling unchanged
        home, proj, fakes, daemon = _setup(tmp, "rev", proposals=[_candidate()], child_reply=lambda cmd: _Proc(3, "", "gpu run failed"))
        assert daemon.tick()["state"] == "yield_gpu"
        assert daemon.tick()["state"] == "yield_gpu"
        assert fakes.classes() == ["child_crash"], fakes.filed
        assert len(fakes.posts) == 2, fakes.posts

        # never filed: a preempted review and a missing model
        pre = json.dumps({"state": "preempted", "detail": "Review preempted (SIGTERM)"}) + "\n"
        home, proj, fakes, daemon = _setup(tmp, "pre", proposals=[_candidate()], child_reply=lambda cmd: _Proc(1, pre))
        assert daemon.tick()["state"] == "yield_gpu"
        home2, proj2, fakes2, daemon2 = _setup(tmp, "nomodel", child_reply=lambda cmd: _Proc(1, "", "model 'x' not found"))
        assert daemon2.tick()["state"] == "no_model"
        fakes.now[0] += 7 * 3600
        fakes2.now[0] += 7 * 3600
        assert daemon.tick()["state"] == "yield_gpu" and daemon2.tick()["state"] == "no_model"
        assert fakes.filed == [] and fakes2.filed == [], (fakes.filed, fakes2.filed)

        # writeback: scout.decide error in _sync_writebacks
        home, proj, fakes, daemon = _setup(tmp, "wb", decide_error=OSError("disk says no"))
        inbox = proposer_inbox.path(proj)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text('{"ev": "add", "id": "f1", "mode": "bugfix"}\n{"ev": "done", "id": "f1"}\n', encoding="utf-8")
        daemon._sync_writebacks(proj, "bugfix", fakes.scout_path)
        daemon._sync_writebacks(proj, "bugfix", fakes.scout_path)
        assert fakes.classes() == ["writeback"], fakes.filed
        assert "OSError: disk says no" in fakes.filed[0][1], fakes.filed[0][1]
        assert _read_log(home).count("writeback error root=") == 2

        # stuck: no_scout for 30 min, yield_cpu for 6 h; filed once each
        home, proj, fakes, daemon = _setup(tmp, "noscout")
        fakes.locator = lambda _r: None
        assert daemon.tick()["state"] == "no_scout"
        fakes.now[0] += 30 * 60 - 1
        daemon.tick()
        assert fakes.filed == [], fakes.filed
        fakes.now[0] += 1
        daemon.tick()
        fakes.now[0] += 3600
        daemon.tick()
        assert fakes.classes() == ["stuck"], fakes.filed
        assert "no_scout" in fakes.filed[0][0] and proj not in fakes.filed[0][2], fakes.filed[0]

        home, proj, fakes, daemon = _setup(tmp, "cpu", cpu=99.0)
        assert daemon.tick()["state"] == "yield_cpu"
        fakes.now[0] += 6 * 3600 - 1
        daemon.tick()
        assert fakes.filed == [], fakes.filed
        fakes.now[0] += 1
        daemon.tick()
        daemon.tick()
        assert fakes.classes() == ["stuck"], fakes.filed
        assert "yield_cpu" in fakes.filed[0][0], fakes.filed[0]
        assert fakes.child_cmds == [] and fakes.spawns == [], (fakes.child_cmds, fakes.spawns)


def _raise_at_one_line(message):
    try:
        raise ValueError(message)
    except ValueError as exc:
        return exc


def test_dedupe_and_daily_cap():
    with tempfile.TemporaryDirectory() as tmp:
        home, proj, fakes, daemon = _setup(tmp, "cap")
        reported = home / proposer_daemon.REPORTED_JSON

        key = daemon.report_fault("exception", "queue 1 broke", "title a", "detail a")
        assert re.match(KEY_RE % "exception", key), key
        assert key == proposer_daemon.incident_key("exception", "queue 1 broke")
        assert daemon.report_fault("exception", "queue 22 broke", "title a", "detail a") is None, "digits are stripped from the fingerprint"
        assert len(fakes.filed) == 1 and fakes.filed[0][2] == key, fakes.filed
        assert list(json.loads(reported.read_text(encoding="utf-8"))) == [key]

        # exception fingerprint: class, exception type and top traceback file:line; not the message
        k1 = proposer_daemon.incident_key("exception", _raise_at_one_line("one"))
        k2 = proposer_daemon.incident_key("exception", _raise_at_one_line("two"))
        assert k1 == k2 and re.match(KEY_RE % "exception", k1), (k1, k2)
        assert proposer_daemon.incident_key("writeback", _raise_at_one_line("one")) != k1

        for name in ("b", "c", "d", "e"):
            assert daemon.report_fault("exception", "fault " + name, "title " + name, "detail") is not None
        assert len(fakes.filed) == 5, fakes.filed
        assert daemon.report_fault("exception", "fault f", "title f", "detail") is None
        assert daemon.report_fault("exception", "fault g", "title g", "detail") is None
        assert len(fakes.filed) == 5, "cap is 5 new tickets per 24 h"
        assert _read_log(home).count("fault cap reached") == 1, _read_log(home)
        assert len(json.loads(reported.read_text(encoding="utf-8"))) == 5

        fakes.now[0] += 24 * 3600 + 1
        assert daemon.report_fault("exception", "fault f", "title f", "detail") is not None
        assert len(fakes.filed) == 6, fakes.filed

        # filer=None: log only, no state file, no subprocess
        home2, proj2, fakes2, _d = _setup(tmp, "nofiler")
        quiet = fakes2.daemon(home2, with_filer=False)
        assert quiet.report_fault("exception", "fault a", "title a", "detail") is None
        assert fakes2.filed == [] and not (home2 / proposer_daemon.REPORTED_JSON).exists()
        assert "fault exception proposer:exception:" in _read_log(home2)


def test_failing_filer_does_not_stop_tick():
    with tempfile.TemporaryDirectory() as tmp:
        home, proj, fakes, daemon = _setup(
            tmp, "badfiler", filer_error=RuntimeError("filer down"), child_reply=lambda cmd: _Proc(2, "", "KeyError: 'x'"))
        st = daemon.tick()
        assert st["state"] == "running", st
        assert proposer_daemon.load_projects(home)[proj]["last_pass"] == fakes.now[0]
        assert "fault filer failed" in _read_log(home) and "filer down" in _read_log(home), _read_log(home)
        assert not (home / proposer_daemon.REPORTED_JSON).exists()
        assert daemon.report_fault("exception", "x", "t", "d") is None, "report_fault never raises"

        def boom():
            raise ValueError("bad tick")

        daemon.tick = boom
        assert _run(daemon, max_ticks=2) == 0

        # the real filer's command line, with an injected runner
        seen = []

        def runner(cmd, **kwargs):
            seen.append((list(cmd), kwargs))
            return _Proc(len(seen) - 1, "", "usage")

        filer = proposer_daemon.make_filer(runner=runner)
        filer("T", "D", "proposer:exception:0123456789ab")
        harness_py = str(Path(proposer_daemon.__file__).resolve().parent / "harness.py")
        assert seen[0][0] == ["python3", harness_py, "harness-bug", "T", "--detail", "D", "--reporter", "proposer",
                              "--incident", "proposer:exception:0123456789ab", "--no-wait"], seen[0][0]
        assert seen[0][1].get("timeout") == 30, seen[0][1]
        try:
            filer("T", "D", "K")
        except RuntimeError:
            pass
        else:
            raise AssertionError("a non-zero harness-bug exit must raise")

        # main() 'run' wires the real filer; ProposerDaemon defaults to none
        assert fakes.daemon(home, with_filer=False).filer is None
        with mock.patch.object(proposer_daemon, "ProposerDaemon") as cls:
            proposer_daemon.main(["run", "--version", "1.0.10"])
        assert callable(cls.call_args.kwargs.get("filer")), cls.call_args


def test_registry_leak_filed_once_and_temp_root_not_registered():
    with tempfile.TemporaryDirectory() as tmp:
        home, keep, fakes, daemon = _setup(tmp, "leak")
        gone = [_make_project(tmp, "gone%d" % i) for i in range(3)]
        for g in gone[:2]:
            proposer_daemon.register_project(g, home=home, clock=lambda: 101.0)
            os.rmdir(Path(g) / ".claude" / "harness")
        daemon.tick()
        assert set(proposer_daemon.load_projects(home)) == {keep}
        proposer_daemon.register_project(gone[2], home=home, clock=lambda: 102.0)
        os.rmdir(Path(gone[2]) / ".claude" / "harness")
        daemon.tick()
        assert set(proposer_daemon.load_projects(home)) == {keep}
        assert _read_log(home).count("dropped registry root without .claude/harness/: ") == 3, _read_log(home)
        assert fakes.classes() == ["registry_leak"], fakes.filed
        title, detail, key = fakes.filed[0]
        assert re.match(KEY_RE % "registry_leak", key), key
        assert key == proposer_daemon.incident_key("registry_leak", "registry_leak without .claude/harness/"), key
        assert not any(g in key or g in title for g in gone), (key, title)

        # a temp root on the default home: register_project and ensure do nothing at all
        fake_home = Path(tmp) / "userhome"
        fake_home.mkdir()
        spawns = []
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
            default = Path(os.path.expanduser(proposer_daemon.DEFAULT_HOME))
            assert str(default).startswith(str(fake_home)), default
            assert proposer_daemon.register_project(keep, env={}) is None
            assert proposer_daemon.register_project(keep, home=default) is None
            res = proposer_daemon.ensure(keep, "1.0.10", env={}, spawn=lambda *a, **k: spawns.append(a))
            assert res == "skipped", res
            assert spawns == [] and not default.exists() and list(fake_home.iterdir()) == [], list(fake_home.iterdir())
        # with an overridden home a temp root is still allowed
        other = Path(tmp) / "home_other"
        assert isinstance(proposer_daemon.register_project(keep, home=other), dict)
        assert keep in proposer_daemon.load_projects(other)
        assert isinstance(proposer_daemon.register_project(keep, env={proposer_daemon.ENV_HOME: str(other)}), dict)


def test_real_home_refused_in_test_run():
    real = Path(os.path.expanduser(proposer_daemon.DEFAULT_HOME))
    assert os.environ.get("HX_TEST_RUN") == "1", "scratch_tmp exports HX_TEST_RUN=1"
    scratch_home = os.environ.get(proposer_daemon.ENV_HOME) or ""
    assert Path(scratch_home) != real and scratch_home, scratch_home
    assert proposer_daemon.home_dir() == Path(scratch_home)

    for kwargs in ({"env": {}}, {"env": {"HX_TEST_RUN": "1"}}, {"home": str(real)},
                   {"env": {proposer_daemon.ENV_HOME: proposer_daemon.DEFAULT_HOME, "HX_TEST_RUN": "1"}}):
        try:
            proposer_daemon.home_dir(**kwargs)
        except RuntimeError as exc:
            assert "HX_TEST_RUN" in str(exc), exc
        else:
            raise AssertionError("home_dir(%r) must refuse the real home in a test run" % (kwargs,))
    try:
        proposer_daemon.ProposerDaemon("1.0.10", env={})
    except RuntimeError:
        pass
    else:
        raise AssertionError("a daemon on the real home must be refused in a test run")

    with tempfile.TemporaryDirectory() as tmp:
        env = {proposer_daemon.ENV_HOME: tmp, "HX_TEST_RUN": "1"}
        assert proposer_daemon.home_dir(env=env) == Path(tmp)
        assert proposer_daemon.home_dir(home=tmp, env={}) == Path(tmp)

    with mock.patch.dict(os.environ):
        del os.environ["HX_TEST_RUN"]
        assert proposer_daemon.home_dir(env={}) == real, "outside a test run the default home is returned"


TESTS = [
    test_each_fault_class_files_once,
    test_dedupe_and_daily_cap,
    test_failing_filer_does_not_stop_tick,
    test_registry_leak_filed_once_and_temp_root_not_registered,
    test_real_home_refused_in_test_run,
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
