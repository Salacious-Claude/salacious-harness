"""Tests for tts.py. Fakes only, no GPU, no torch. Run: python3 test_tts.py"""
import os
import sys
import threading

import tts

N = 2205  # 0.1 s at 22050 Hz


def pcm(n, rate=24000):
    import struct
    return struct.pack("<%dh" % n, *([100] * n)), rate


class FakeEngine:
    def __init__(self, name, rate=24000, n=2400, ok=True, raises=False, gate=None):
        self.name, self.rate, self.n = name, rate, n
        self.ok, self.raises = ok, raises
        self.loaded = False
        self.loads = self.unloads = 0
        self.gate = gate  # threading.Event: load blocks until set

    def available(self):
        return self.ok

    def load(self):
        if self.gate:
            self.gate.wait(5)
        self.loaded = True
        self.loads += 1

    def unload(self):
        self.loaded = False
        self.unloads += 1

    def synth(self, text):
        if self.raises:
            raise RuntimeError("cuda oom")
        return pcm(self.n, self.rate)


def make(f5=None, piper=None, free=True):
    f5 = f5 or FakeEngine("f5")
    piper = piper or FakeEngine("piper", rate=22050, n=N)
    piper.loaded = True
    t = tts.TTS(f5=f5, piper=piper, gate=lambda: free)
    return t, f5, piper


def test_piper_while_loading():
    ev = threading.Event()
    f5 = FakeEngine("f5", gate=ev)
    t, f5, piper = make(f5=f5)
    t.load_async()
    out = t.synth("Hi.")
    assert t.engine == "piper", t.engine
    assert isinstance(out, bytes)
    ev.set()
    t.wait_loaded(5)
    t.synth("Hi.")
    assert t.engine == "f5", t.engine


def test_f5_when_ready_and_gate_free():
    t, f5, piper = make()
    t.load_async()
    t.wait_loaded(5)
    out = t.synth("Hello.")
    assert t.engine == "f5" and len(out) == 2400 * 2, (t.engine, len(out))


def test_gate_busy_uses_piper_and_unloads():
    state = {"free": True}
    f5 = FakeEngine("f5")
    piper = FakeEngine("piper", rate=22050, n=N)
    piper.loaded = True
    t = tts.TTS(f5=f5, piper=piper, gate=lambda: state["free"])
    t.load_async()
    t.wait_loaded(5)
    t.synth("a.")
    assert t.engine == "f5"
    state["free"] = False
    t.synth("b.")
    assert t.engine == "piper" and f5.loaded is False and f5.unloads == 1
    state["free"] = True
    t.synth("c.")  # reloads in background, Piper meanwhile or F5 after load
    t.wait_loaded(5)
    t.synth("d.")
    assert t.engine == "f5" and f5.loads == 2


def test_f5_raises_falls_back_same_sentence():
    f5 = FakeEngine("f5", raises=True)
    t, f5, piper = make(f5=f5)
    t.load_async()
    t.wait_loaded(5)
    out = t.synth("Hello.")
    assert t.engine == "piper" and len(out) > 0
    assert f5.loaded is False and f5.unloads == 1


def test_missing_ref_piper_only():
    f5 = FakeEngine("f5", ok=False)
    t, f5, piper = make(f5=f5)
    t.load_async()
    t.wait_loaded(5)
    t.synth("Hello.")
    assert t.engine == "piper" and f5.loads == 0


def test_resample_24k_int16():
    t, f5, piper = make()
    out = t.synth("x")  # F5 not loaded: Piper at 22050
    assert t.engine == "piper"
    assert len(out) % 2 == 0
    want = round(N * 24000 / 22050)
    assert abs(len(out) // 2 - want) <= 1, (len(out) // 2, want)


def test_real_engines_lazy():
    import tempfile
    e = tts.F5Engine(ref_wav="/nonexistent/x.wav", ref_txt="/nonexistent/x.txt")
    assert e.available() is False
    assert tts.gpu_free(probe=lambda: 8000, lock_env="NOPE_LOCK_ENV") is True
    assert tts.gpu_free(probe=lambda: 1000, lock_env="NOPE_LOCK_ENV") is False
    assert tts.gpu_free(probe=lambda: None, lock_env="NOPE_LOCK_ENV") is False
    with tempfile.TemporaryDirectory() as d:
        lock = os.path.join(d, "gpu.lock")
        os.environ["JARVIS_GPU_LOCK"] = lock
        try:
            assert tts.gpu_free(probe=lambda: 8000) is True  # not held
            open(lock, "w").write("1")
            assert tts.gpu_free(probe=lambda: 8000, lock_held=lambda p: True) is False
        finally:
            del os.environ["JARVIS_GPU_LOCK"]


def test_no_heavy_imports():
    assert "torch" not in sys.modules and "f5_tts" not in sys.modules


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                fails += 1
                print("FAIL", name, repr(e))
    print("PASS test_tts" if not fails else "FAILED %d" % fails)
    sys.exit(1 if fails else 0)
