"""Tests for templates/console/quota_forecast.py. Run: python3 tests/console/test_quota_forecast.py"""
import contextlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "templates" / "console"))

import quota_forecast as qf  # noqa: E402

NOW = 1_800_000_000
HOUR = 3600
FAR = NOW + 1000 * HOUR


@contextlib.contextmanager
def quota_dir():
    """Point HARNESS_QUOTA_DIR at a fresh temp directory for one test."""
    old = os.environ.get("HARNESS_QUOTA_DIR")
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["HARNESS_QUOTA_DIR"] = tmp
        try:
            yield Path(tmp)
        finally:
            if old is None:
                del os.environ["HARNESS_QUOTA_DIR"]
            else:
                os.environ["HARNESS_QUOTA_DIR"] = old


def fill(key, pcts, reset_at, step=300, end=NOW):
    """Add one sample per pct, step seconds apart, the last one at end."""
    first = end - step * (len(pcts) - 1)
    for i, pct in enumerate(pcts):
        qf.add_sample(key, pct, reset_at, first + i * step)


def close(got, want):
    assert got is not None and math.isclose(got, want, rel_tol=1e-9), f"{got} != {want}"


def test_slope_and_eta():
    with quota_dir():
        # 1 pct per 5 min = 12 pct/h; the sample an hour back is outside the 30 min window.
        qf.add_sample("claude5h", 0, FAR, NOW - HOUR)
        fill("claude5h", [40, 41, 42, 43, 44, 45, 46], FAR)
        close(qf.slope("claude5h", NOW), 12)
        got = qf.forecast("claude5h", NOW)
        close(got["rate_per_h"], 12)
        close(got["eta_s"], (100 - 46) / 12 * 3600)

        # Weekly keys look back 6 h: 2 pct/h, the sample 8 h back is outside.
        qf.add_sample("codexwk", 0, FAR, NOW - 8 * HOUR)
        fill("codexwk", [20, 22, 24, 26, 28, 30, 32], FAR, step=HOUR)
        close(qf.slope("codexwk", NOW), 2)
        got = qf.forecast("codexwk", NOW)
        close(got["rate_per_h"], 2)
        close(got["eta_s"], (100 - 32) / 2 * 3600)

        # Uneven samples: the least-squares fit, not the line through the end points.
        fill("codex5h", [10, 10, 13, 13], FAR, step=600)
        close(qf.slope("codex5h", NOW), 7.2)


def test_reset_crossing_ignored():
    with quota_dir():
        # pct drop with the same reset_at: only 1, 2, 3 count.
        fill("claude5h", [80, 90, 1, 2, 3], FAR)
        close(qf.slope("claude5h", NOW), 12)
        close(qf.forecast("claude5h", NOW)["eta_s"], (100 - 3) / 12 * 3600)

        # reset_at change without a pct drop: only 10, 11, 12 count.
        fill("codex5h", [1, 2], NOW - 600, end=NOW - 900)
        fill("codex5h", [10, 11, 12], FAR)
        close(qf.slope("codex5h", NOW), 12)

        # Fewer than 3 samples since the reset: the older ones do not fill the gap.
        fill("geminipro5h", [80, 85, 90, 1, 2], FAR)
        assert qf.slope("geminipro5h", NOW) is None
        got = qf.forecast("geminipro5h", NOW)
        assert (got["state"], got["eta_s"]) == ("ok", None), got


def test_needs_three_samples_and_positive_slope():
    with quota_dir():
        # reset_at is far away, so a forecast made by mistake would be 'watch' or 'hard'.
        got = qf.forecast("claude5h", NOW)
        assert (got["state"], got["eta_s"]) == ("ok", None), got

        fill("claude5h", [95, 97], FAR)
        got = qf.forecast("claude5h", NOW)
        assert (got["state"], got["eta_s"]) == ("ok", None), got

        qf.add_sample("claude5h", 99, FAR, NOW + 300)
        got = qf.forecast("claude5h", NOW + 300)
        assert got["state"] == "hard" and got["eta_s"] is not None, got

        fill("codex5h", [95, 95, 95, 95], FAR)
        got = qf.forecast("codex5h", NOW)
        assert (got["state"], got["eta_s"]) == ("ok", None), got

        fill("geminipro5h", [98, 97, 96, 95], FAR)
        got = qf.forecast("geminipro5h", NOW)
        assert (got["state"], got["eta_s"]) == ("ok", None), got


def test_states_ok_watch_hard():
    with quota_dir():
        # 12 pct/h from 46: empty in 16200 s.
        rising = [40, 41, 42, 43, 44, 45, 46]
        fill("claude5h", rising, FAR)
        got = qf.forecast("claude5h", NOW)
        assert got["state"] == "watch", got
        eta_s = got["eta_s"]

        # Empty exactly at the reset is still ok; a minute before it is watch.
        fill("codex5h", rising, NOW + eta_s)
        assert qf.forecast("codex5h", NOW)["state"] == "ok"
        fill("geminipro5h", rising, NOW + eta_s + 60)
        assert qf.forecast("geminipro5h", NOW)["state"] == "watch"

    with quota_dir():
        # 12 pct/h: 89 is empty in 3300 s, 90 in 3000 s.
        fill("claude5h", [86, 87, 88, 89], NOW + HOUR)
        assert qf.forecast("claude5h", NOW)["state"] == "watch"
        fill("codex5h", [87, 88, 89, 90], NOW + HOUR)
        assert qf.forecast("codex5h", NOW)["state"] == "hard"
        fill("geminipro5h", [87, 88, 89, 90], NOW + 1000)
        got = qf.forecast("geminipro5h", NOW)
        assert got["state"] == "ok" and got["eta_s"] is not None, got


def test_ring_keeps_24h_and_writes_forecast_file():
    with quota_dir() as folder:
        qf.add_sample("claude5h", 5, FAR, NOW - 25 * HOUR)
        qf.add_sample("codexwk", 6, FAR, NOW - 24 * HOUR - 1)
        qf.add_sample("claude5h", 7, FAR, NOW - 23 * HOUR)
        qf.add_sample("claude5h", 8, FAR, NOW)
        samples = json.loads((folder / "samples.json").read_text(encoding="utf-8"))
        assert samples == {"claude5h": [[NOW - 23 * HOUR, 7, FAR], [NOW, 8, FAR]]}, samples

    with quota_dir() as folder:
        fill("claude5h", [87, 88, 89], NOW + HOUR, end=NOW - 300)
        qf.evaluate({
            "claude5h": {"pct": 90, "reset_at": NOW + HOUR},
            "codexwk": {"pct": 10, "reset_at": FAR},
            "geminiprowk": {"pct": None, "reset_at": FAR},
        }, NOW)

        samples = json.loads((folder / "samples.json").read_text(encoding="utf-8"))
        assert set(samples) == {"claude5h", "codexwk"}, samples
        assert samples["claude5h"][-1] == [NOW, 90, NOW + HOUR], samples
        assert samples["codexwk"] == [[NOW, 10, FAR]], samples

        data = json.loads((folder / "forecast.json").read_text(encoding="utf-8"))
        assert set(data) == {"as_of", "meters"} and data["as_of"] == NOW, data
        meters = data["meters"]
        assert set(meters) == {"claude5h", "codexwk", "geminiprowk"}, meters
        hot = meters["claude5h"]
        close(hot.pop("eta_s"), 3000)
        close(hot.pop("rate_per_h"), 12)
        assert hot == {"state": "hard", "pct": 90, "reset_at": NOW + HOUR}, hot
        assert meters["codexwk"] == {
            "state": "ok", "eta_s": None, "rate_per_h": None, "pct": 10, "reset_at": FAR}, meters
        assert meters["geminiprowk"] == {
            "state": "ok", "eta_s": None, "rate_per_h": None, "pct": None, "reset_at": FAR}, meters

        # No temp file is left behind.
        assert {p.name for p in folder.iterdir()} == {"samples.json", "forecast.json"}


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
