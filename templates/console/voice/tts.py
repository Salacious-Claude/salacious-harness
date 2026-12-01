"""Jarvis TTS: F5 (GPU, cloned voice) with Piper (CPU) as fallback.

One interface: TTS.synth(sentence) -> bytes, 24 kHz mono int16 PCM.
TTS.engine names the engine that produced the last sentence ("f5" or "piper").
torch and f5_tts are imported only inside F5Engine.load().
"""
import array
import os
import subprocess
import threading

OUT_RATE = 24000
MIN_FREE_MB = 1536  # F5 smoke peak 0.75 GB; 2x headroom beside the shared 16 GB card
AI_SHARED = os.path.expanduser("~/ai-shared")
REF_WAV = os.path.join(AI_SHARED, "voice", "jarvis_ref.wav")
REF_TXT = os.path.join(AI_SHARED, "voice", "jarvis_ref.txt")
HF_HOME = os.path.join(AI_SHARED, "models", "hf")
PIPER_MODEL = os.path.join(AI_SHARED, "models", "piper", "en_GB-alan-medium.onnx")


def vram_free_mb():
    """Free VRAM in MiB from nvidia-smi, or None when it cannot be read."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        return int(out.stdout.strip().splitlines()[0])
    except Exception:  # noqa: BLE001
        return None


def _flock_held(path):
    """True when another process holds an flock on path. Missing file: not held."""
    import fcntl
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def gpu_free(probe=vram_free_mb, lock_env="JARVIS_GPU_LOCK", lock_held=_flock_held,
             min_mb=MIN_FREE_MB):
    """Non-blocking gate: False when the GPU lock is held or free VRAM < min_mb."""
    path = os.environ.get(lock_env)
    if path and lock_held(path):
        return False
    free = probe()
    return free is not None and free >= min_mb


def resample_int16(pcm, src, dst=OUT_RATE):
    """Linear resample of mono int16 little-endian bytes from src Hz to dst Hz."""
    if src == dst or not pcm:
        return pcm
    a = array.array("h")
    a.frombytes(pcm)
    n = len(a)
    m = round(n * dst / src)
    out = array.array("h", bytes(2 * m))
    step = src / dst
    for i in range(m):
        pos = i * step
        j = int(pos)
        k = min(j + 1, n - 1)
        j = min(j, n - 1)
        f = pos - j
        out[i] = int(a[j] + (a[k] - a[j]) * f)
    return out.tobytes()


class F5Engine:
    """F5-TTS voice clone. Lazy: f5_tts and torch load in load()."""
    name = "f5"

    def __init__(self, ref_wav=REF_WAV, ref_txt=REF_TXT, device=None):
        self.ref_wav, self.ref_txt, self.device = ref_wav, ref_txt, device
        self.loaded = False
        self._model = None
        self._ref_text = ""

    def available(self):
        return os.path.isfile(self.ref_wav) and os.path.isfile(self.ref_txt)

    def load(self):
        os.environ.setdefault("HF_HOME", HF_HOME)
        from f5_tts.api import F5TTS  # heavy: torch
        with open(self.ref_txt, encoding="utf-8") as f:
            self._ref_text = f.read().strip()
        self._model = F5TTS(device=self.device)
        self.loaded = True

    def unload(self):
        self._model = None
        self.loaded = False
        try:
            import sys
            torch = sys.modules.get("torch")
            if torch is not None and torch.cuda.is_available():
                import gc
                gc.collect()
                torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001
            pass

    def synth(self, text):
        wav, sr, _spec = self._model.infer(self.ref_wav, self._ref_text, text)
        import numpy as np
        pcm = (np.clip(np.asarray(wav, dtype="float32"), -1, 1) * 32767).astype("<i2").tobytes()
        return pcm, int(sr)


class PiperEngine:
    """Piper on CPU. Loads on first use."""
    name = "piper"

    def __init__(self, model=PIPER_MODEL):
        self.model = model
        self.loaded = False
        self._voice = None

    def available(self):
        return os.path.isfile(self.model)

    def load(self):
        from piper import PiperVoice
        self._voice = PiperVoice.load(self.model)
        self.loaded = True

    def unload(self):
        self._voice = None
        self.loaded = False

    def synth(self, text):
        if not self.loaded:
            self.load()
        parts, rate = [], 22050
        for chunk in self._voice.synthesize(text):
            parts.append(chunk.audio_int16_bytes)
            rate = chunk.sample_rate
        return b"".join(parts), rate


class TTS:
    def __init__(self, f5=None, piper=None, gate=gpu_free):
        self.f5 = f5 or F5Engine()
        self.piper = piper or PiperEngine()
        self.gate = gate
        self.engine = None
        self._loading = threading.Event()
        self._loaded_evt = threading.Event()
        self._lock = threading.Lock()
        self._thread = None

    def load_async(self):
        """Start loading F5 in a background thread; no-op if loading or loaded."""
        with self._lock:
            if self.f5.loaded or (self._thread and self._thread.is_alive()):
                return
            if not self.f5.available():
                self._loaded_evt.set()
                return
            self._loaded_evt.clear()
            self._thread = threading.Thread(target=self._load, daemon=True)
            self._thread.start()

    def _load(self):
        try:
            self.f5.load()
        except Exception:  # noqa: BLE001
            self.f5.loaded = False
        finally:
            self._loaded_evt.set()

    def wait_loaded(self, timeout=None):
        return self._loaded_evt.wait(timeout)

    def _piper(self, text):
        pcm, rate = self.piper.synth(text)
        self.engine = "piper"
        return resample_int16(pcm, rate)

    def synth(self, text):
        if not self.f5.available():
            return self._piper(text)
        if not self.gate():
            if self.f5.loaded:
                self.f5.unload()
            return self._piper(text)
        if not self.f5.loaded:
            self.load_async()
            return self._piper(text)
        try:
            pcm, rate = self.f5.synth(text)
        except Exception:  # noqa: BLE001
            self.f5.unload()
            return self._piper(text)
        self.engine = "f5"
        return resample_int16(pcm, rate)
