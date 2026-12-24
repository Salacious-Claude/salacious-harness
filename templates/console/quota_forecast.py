"""Quota burn-rate forecast: sample ring, least-squares slope and state per meter.

Times (now, reset_at, sample timestamps) are epoch seconds; the caller always passes now.
"""
import json
import os
from pathlib import Path
import tempfile

__all__ = ["KEYS", "state_dir", "add_sample", "slope", "forecast", "evaluate"]

KEYS = ("claude5h", "claudewk", "fablewk", "codex5h", "codexwk", "geminipro5h", "geminiprowk")

KEEP_S = 24 * 3600
WINDOW_5H_S = 30 * 60
WINDOW_WK_S = 6 * 3600
MIN_SAMPLES = 3
HARD_PCT = 90


def state_dir():
    """Return the state directory, creating it when missing."""
    env = os.environ.get("HARNESS_QUOTA_DIR")
    path = Path(env) if env else Path.home() / ".claude" / "harness-quota"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _check_key(key):
    if key not in KEYS:
        raise ValueError(f"unsupported quota key: {key!r}")


def _write_json(name, data):
    folder = state_dir()
    fd, tmp = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, folder / name)
    except BaseException:
        os.unlink(tmp)
        raise


def _load_samples():
    """Read samples.json; a missing or unparsable file counts as an empty ring."""
    try:
        data = json.loads((state_dir() / "samples.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def add_sample(key, pct, reset_at, now):
    """Append [now, pct, reset_at] for key and drop every sample older than 24 h."""
    _check_key(key)
    samples = _load_samples()
    samples.setdefault(key, []).append([now, pct, reset_at])
    kept = {k: [s for s in rows if s[0] >= now - KEEP_S] for k, rows in samples.items()}
    _write_json("samples.json", {k: rows for k, rows in kept.items() if rows})


def _usable(key, now):
    """Samples in the key's window, after the last pct drop or reset_at change."""
    _check_key(key)
    window = WINDOW_5H_S if key.endswith("5h") else WINDOW_WK_S
    rows = [s for s in _load_samples().get(key, []) if now - window <= s[0] <= now]
    start = 0
    for i in range(1, len(rows)):
        if rows[i][1] < rows[i - 1][1] or rows[i][2] != rows[i - 1][2]:
            start = i
    return rows[start:]


def _fit(rows):
    """Least-squares slope in pct per hour; None when the samples cannot give one."""
    if len(rows) < MIN_SAMPLES:
        return None
    mean_t = sum(r[0] for r in rows) / len(rows)
    mean_p = sum(r[1] for r in rows) / len(rows)
    spread = sum((r[0] - mean_t) ** 2 for r in rows)
    if spread == 0:
        return None
    return sum((r[0] - mean_t) * (r[1] - mean_p) for r in rows) / spread * 3600


def slope(key, now):
    """Burn rate of key in pct per hour, or None with fewer than 3 usable samples."""
    return _fit(_usable(key, now))


def forecast(key, now):
    """Return {state, eta_s, rate_per_h}; eta_s is None when there is no forecast."""
    rows = _usable(key, now)
    rate = _fit(rows)
    if rate is None or rate <= 0:
        return {"state": "ok", "eta_s": None, "rate_per_h": rate}
    _, pct, reset_at = rows[-1]
    eta_s = (100 - pct) / rate * 3600
    state = "ok"
    if reset_at is not None and now + eta_s < reset_at:
        state = "hard" if pct >= HARD_PCT else "watch"
    return {"state": state, "eta_s": eta_s, "rate_per_h": rate}


def evaluate(meters, now):
    """Sample and forecast every meter, write forecast.json and return its content.

    meters is {key: {pct, reset_at}}. A meter with pct None is stale: no sample, no forecast.
    """
    for key in meters:
        _check_key(key)
    out = {}
    for key, meter in meters.items():
        pct, reset_at = meter["pct"], meter["reset_at"]
        if pct is None:
            result = {"state": "ok", "eta_s": None, "rate_per_h": None}
        else:
            add_sample(key, pct, reset_at, now)
            result = forecast(key, now)
        out[key] = {**result, "pct": pct, "reset_at": reset_at}
    data = {"as_of": now, "meters": out}
    _write_json("forecast.json", data)
    return data
