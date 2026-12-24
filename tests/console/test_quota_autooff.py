"""Tests for templates/console/quota_autooff.py. Run: python3 tests/console/test_quota_autooff.py"""
import contextlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "templates" / "console"))

import quota_autooff as qa  # noqa: E402

NOW = 1_800_000_000
RESET = NOW + 3600
BY = "quota-forecast"
SINCE = "2027-01-15 08:00"
LATER = "2027-01-15 08:30"


class FakeProviders:
    """In-memory stand-in for templates/harness/providers.py: state() and set_off(), with every set_off recorded."""

    def __init__(self):
        self.rows = {}
        self.calls = []
        self.clock = SINCE

    def state(self):
        return {name: dict(row) for name, row in self.rows.items()}

    def set_off(self, name, off, by=""):
        self.calls.append((name, off, by))
        if off:
            self.rows[name] = {"since": self.clock, "by": by}
        else:
            self.rows.pop(name, None)


@contextlib.contextmanager
def quota_dir():
    """Point HARNESS_QUOTA_DIR at a fresh temp directory for one test."""
    old = os.environ.get("HARNESS_QUOTA_DIR")
    tmp = tempfile.mkdtemp()
    os.environ["HARNESS_QUOTA_DIR"] = tmp
    try:
        yield Path(tmp)
    finally:
        if old is None:
            del os.environ["HARNESS_QUOTA_DIR"]
        else:
            os.environ["HARNESS_QUOTA_DIR"] = old
        shutil.rmtree(tmp)


def forecast(state="hard", keys=("codex5h",), reset_at=RESET):
    meter = {"state": state, "eta_s": 60, "rate_per_h": 50.0, "pct": 95, "reset_at": reset_at}
    return {"as_of": NOW, "meters": {key: dict(meter) for key in keys}}


def saved(folder):
    return json.loads((folder / "autooff.json").read_text(encoding="utf-8"))


def switched_off(fake):
    """Two hard steps: codex is now off by quota-forecast with a marker."""
    qa.step(forecast(), NOW, fake)
    qa.step(forecast(), NOW + 60, fake)
    assert fake.calls == [("codex", True, BY)], fake.calls


def test_off_after_two_consecutive_hard():
    with quota_dir() as folder:
        fake = FakeProviders()
        # hard, not hard, hard, meter missing, hard: never two in a row
        for i, fc in enumerate([forecast(), forecast("watch"), forecast(), forecast(keys=()), forecast()]):
            qa.step(fc, NOW + i * 60, fake)
            assert fake.calls == [], (i, fake.calls)
        qa.step(forecast(), NOW + 300, fake)
        assert fake.calls == [("codex", True, BY)], fake.calls
        assert saved(folder)["markers"] == {
            "codex": {"meter": "codex5h", "reset_at": RESET, "since": SINCE, "off_at": NOW + 300}}
        log = [json.loads(line) for line in (folder / "autooff.log.jsonl").read_text(encoding="utf-8").splitlines()]
        assert [(row["action"], row["provider"], row["meter"]) for row in log] == [("off", "codex", "codex5h")], log
        qa.step(forecast(), NOW + 360, fake)  # the marker exists: no second off
        assert len(fake.calls) == 1, fake.calls
        assert sorted(p.name for p in folder.iterdir()) == ["autooff.json", "autooff.log.jsonl"]


def test_no_reoff_within_10_min_of_on():
    with quota_dir() as folder:
        fake = FakeProviders()
        switched_off(fake)
        fake.calls.clear()
        again = forecast(reset_at=RESET + 5 * 3600)
        for at in (RESET, RESET + 300, RESET + 599):
            qa.step(again, at, fake)
            assert fake.calls == [("codex", False, BY)], (at, fake.calls)
        assert saved(folder)["last_on"] == {"codex": RESET}
        qa.step(again, RESET + 601, fake)
        assert fake.calls == [("codex", False, BY), ("codex", True, BY)], fake.calls


def test_owner_off_gets_no_marker_and_is_never_lifted():
    with quota_dir() as folder:
        fake = FakeProviders()
        fake.rows["codex"] = {"since": SINCE, "by": "owner"}
        for at in (NOW, NOW + 60, NOW + 120, RESET, RESET + 3600):
            qa.step(forecast(), at, fake)
            assert saved(folder)["markers"] == {}, at
        assert fake.calls == [], fake.calls
        assert fake.rows == {"codex": {"since": SINCE, "by": "owner"}}
    with quota_dir() as folder:  # the owner takes over our off within the same minute: same since, other by
        fake = FakeProviders()
        switched_off(fake)
        fake.calls.clear()
        fake.rows["codex"] = {"since": SINCE, "by": "owner"}
        qa.step(forecast(), RESET, fake)
        assert fake.calls == [], fake.calls
        assert fake.rows == {"codex": {"since": SINCE, "by": "owner"}}
        assert saved(folder)["markers"] == {}


def test_reenable_at_reset_only_when_since_matches():
    with quota_dir() as folder:
        fake = FakeProviders()
        switched_off(fake)
        fake.calls.clear()
        qa.step(forecast("ok"), RESET - 1, fake)
        assert fake.calls == [] and "codex" in saved(folder)["markers"], fake.calls
        qa.step(forecast("ok"), RESET, fake)
        assert fake.calls == [("codex", False, BY)], fake.calls
        assert fake.rows == {}
        assert saved(folder)["markers"] == {} and saved(folder)["last_on"] == {"codex": RESET}
    with quota_dir() as folder:  # a newer off row is not the one the marker names
        fake = FakeProviders()
        switched_off(fake)
        fake.calls.clear()
        fake.rows["codex"] = {"since": LATER, "by": BY}
        qa.step(forecast("ok"), RESET, fake)
        assert fake.calls == [], fake.calls
        assert fake.rows == {"codex": {"since": LATER, "by": BY}}
        assert saved(folder)["markers"] == {} and saved(folder)["last_on"] == {}
    with quota_dir() as folder:  # the owner turned codex on: the old hard streak must not switch it off again
        fake = FakeProviders()
        switched_off(fake)
        fake.calls.clear()
        del fake.rows["codex"]
        again = forecast(reset_at=RESET + 5 * 3600)
        qa.step(again, RESET, fake)
        assert fake.calls == [], fake.calls
        assert saved(folder)["markers"] == {} and saved(folder)["last_on"] == {}
        assert saved(folder)["hard"]["codex5h"] == 1, saved(folder)
        qa.step(again, RESET + 60, fake)  # a new streak of two may
        assert fake.calls == [("codex", True, BY)], fake.calls


def test_claude_and_gemini_free_never_switched():
    assert qa.METER_PROVIDER == {
        "codex5h": "codex", "codexwk": "codex", "geminipro5h": "gemini", "geminiprowk": "gemini"}
    others = ("claude5h", "claudewk", "fablewk", "claude", "gemini_free", "geminifree5h")
    with quota_dir() as folder:
        fake = FakeProviders()
        for i in range(4):
            qa.step(forecast(keys=others), NOW + i * 60, fake)
        assert fake.calls == [], fake.calls
        assert saved(folder)["markers"] == {}
    with quota_dir() as folder:  # every meter hard, plus expired markers for providers that are not ours to switch
        fake = FakeProviders()
        marker = {"meter": "claude5h", "reset_at": NOW - 1, "since": SINCE, "off_at": NOW - 60}
        (folder / "autooff.json").write_text(
            json.dumps({"markers": {"claude": marker, "gemini_free": marker}, "last_on": {}, "hard": {}}),
            encoding="utf-8")
        fake.rows = {name: {"since": SINCE, "by": BY} for name in ("claude", "gemini_free")}
        for i in range(4):
            qa.step(forecast(keys=others + tuple(qa.METER_PROVIDER)), NOW + i * 60, fake)
        qa.step(forecast("ok", keys=others + tuple(qa.METER_PROVIDER)), RESET, fake)
        assert fake.calls == [("codex", True, BY), ("gemini", True, BY),
                              ("codex", False, BY), ("gemini", False, BY)], fake.calls
        assert set(fake.rows) == {"claude", "gemini_free"}, fake.rows


def test_corrupt_state_treated_as_empty():
    marker = {"meter": "codex5h", "reset_at": RESET, "since": SINCE, "off_at": NOW - 60}
    no_meter = {key: value for key, value in marker.items() if key != "meter"}
    bad_off_at = {**marker, "off_at": "soon"}
    # the stored streak of 1 must be dropped with the bad marker, or the first hard step would count as the second
    corrupt = [{"codex": {}}] + [
        {"markers": {"codex": bad}, "last_on": {}, "hard": {"codex5h": 1}} for bad in (no_meter, bad_off_at)]
    for raw in corrupt:
        with quota_dir() as folder:
            fake = FakeProviders()
            (folder / "autooff.json").write_text(json.dumps(raw), encoding="utf-8")
            qa.step(forecast(), NOW, fake)
            assert fake.calls == [], (raw, fake.calls)
            state = saved(folder)
            assert state["markers"] == {} and state["last_on"] == {}, (raw, state)
            assert state["hard"]["codex5h"] == 1, (raw, state)
            qa.step(forecast(), NOW + 60, fake)  # the second hard step switches off, as from an empty state
            assert fake.calls == [("codex", True, BY)], (raw, fake.calls)


def test_same_minute_owner_off_not_lifted():
    with quota_dir() as folder:
        fake = FakeProviders()
        switched_off(fake)
        fake.rows["codex"] = {"since": SINCE, "by": ""}  # same since as the marker, but no longer our off
        qa.step(forecast(), RESET, fake)
        assert not [call for call in fake.calls if call[:2] == ("codex", False)], fake.calls
        assert fake.rows == {"codex": {"since": SINCE, "by": ""}}, fake.rows
        assert "codex" not in saved(folder)["markers"], saved(folder)


def test_owner_on_after_expiry_no_same_step_reoff():
    with quota_dir() as folder:
        fake = FakeProviders()
        switched_off(fake)
        del fake.rows["codex"]
        qa.step(forecast(), RESET + 1, fake)
        assert fake.calls == [("codex", True, BY)], fake.calls  # only the off from switched_off
        assert "codex" not in fake.rows, fake.rows
        assert "codex" not in saved(folder)["markers"], saved(folder)
        # _expire resets the streak to 0, then _count_hard counts this step's hard reading
        assert saved(folder)["hard"]["codex5h"] <= 1, saved(folder)


def test_cap_set_after_the_off_lifts_it():
    with quota_dir() as folder:
        fake = FakeProviders()
        week = dict(state="hard", keys=("geminiprowk",))
        for tick in range(2):
            qa.step(forecast(**week), NOW + tick * 60, fake)
        assert "gemini" in fake.rows
        cap = Path(folder) / "gemini_cap.json"
        cap.write_text(json.dumps({"percent": 99, "until": RESET}))
        data = forecast(**week)
        data["meters"]["geminiprowk"]["pct"] = 94

        os.utime(cap, (NOW, NOW))  # a cap from before the off changes nothing
        qa.step(data, NOW + 180, fake)
        assert "gemini" in fake.rows

        os.utime(cap, (NOW + 200, NOW + 200))
        entries = qa.step(data, NOW + 240, fake)
        assert "gemini" not in fake.rows, entries
        assert [e["reason"] for e in entries if e["action"] == "on"] == ["gemini_cap"], entries
        assert "gemini" not in saved(folder)["markers"]


def main():
    failed = 0
    for name, test in list(globals().items()):
        if name.startswith("test_") and callable(test):
            try:
                test()
                print(f"ok   {name}")
            except Exception:
                failed += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
