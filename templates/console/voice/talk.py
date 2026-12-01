"""Conversation controller: routes one utterance to confirm / tell / local LLM / Claude.

Fakes are injectable (router, escalator, tts, I/O callbacks); standard library only.
"""
import collections
import re
import threading
import time
import uuid

import actions
import brain

BARGE_MS = 300
ECHO_S = 30       # how long a spoken sentence can come back through the mic
ECHO_MIN_WORDS = 3
ECHO_SHARE = 0.6  # share of heard words that Jarvis said, from which the utterance is an echo


def _words(text):
    return re.findall(r"[a-z0-9']+", str(text).lower())


def is_echo(heard, said):
    """True when most words of heard were in what Jarvis said (owner 2026-11-20: Jarvis answered
    things nobody said; the mic picks up Jarvis through the speakers)."""
    words = _words(heard)
    spoken = set(w for s in said for w in _words(s))
    if len(words) < ECHO_MIN_WORDS or not spoken:  # "yes" after "Say yes to confirm" is an answer
        return False
    return sum(w in spoken for w in words) >= ECHO_SHARE * len(words)
NO_STATUS = "I have no status available, Sir."
HOLDING = "One moment, Sir. I am asking Claude."
CANCELLED = "Cancelled, Sir."
DONE = "Done, Sir."


class Talk:
    def __init__(self, router, escalator, tts, read_snapshot, send_json, send_pcm,
                 clock=time.monotonic, confirmation=None, log=None):
        self.router, self.escalator, self.tts = router, escalator, tts
        self._read, self._json, self._pcm = read_snapshot, send_json, send_pcm
        self.confirmation = confirmation or actions.Confirmation(clock=clock)
        self.escalations = 0
        self._lock = threading.RLock()
        self._ev = threading.Event()
        self._thread = None
        self._state = "idle"
        self._playback = False
        self._engine = None
        self._clock = clock
        self._said = collections.deque(maxlen=12)  # (time, sentence) Jarvis spoke
        self._log = log or (lambda *a: None)
        self._tm = None  # timing of the reply in progress (owner 2026-11-20: "yes add the timings")

    # ---- output (all guarded by the job's cancel event) ----
    def _emit(self, ev, msg):
        with self._lock:
            if not ev.is_set():
                self._json(msg)

    def _set_state(self, ev, state):
        with self._lock:
            if ev.is_set():
                return
            self._state = state
            self._json({"type": "state", "state": state, "escalations": self.escalations})

    def _speak(self, ev, text):
        """Synthesize and send one sentence; False when cancelled."""
        if ev.is_set():
            return False
        self._set_state(ev, "speaking")
        t0 = time.perf_counter()
        pcm = self.tts.synth(text)
        tm = self._tm
        if tm is not None:
            dt = time.perf_counter() - t0
            tm["tts"].append(dt)
            if tm.get("audio") is None:
                tm["audio"] = time.perf_counter()
        with self._lock:
            if ev.is_set():
                return False
            eng = getattr(self.tts, "engine", None)
            if eng and eng != self._engine:
                self._engine = eng
                self._json({"type": "tts", "engine": eng})
            self._json({"type": "say", "text": text})
            self._said.append((self._clock(), text))
            self._pcm(pcm)
        return True

    def _speak_text(self, ev, text):
        sp = brain.SentenceSplitter()
        for s in sp.feed(text + " ") + sp.flush():
            if not self._speak(ev, s):
                return False
        return True

    # ---- entry points ----
    def _start(self, fn, *args):
        with self._lock:
            self._ev.set()
            ev = self._ev = threading.Event()
            t = self._thread = threading.Thread(target=self._run, args=(ev, fn) + args, daemon=True)
        t.start()

    def _run(self, ev, fn, *args):
        try:
            fn(ev, *args)
        finally:
            self._set_state(ev, "idle")

    def on_utterance(self, text):
        with self._lock:
            now = self._clock()
            recent = [t for at, t in self._said if now - at <= ECHO_S]
            if is_echo(text, recent):
                self._json({"type": "echo", "text": text})
                return
        self._start(self._utterance, text)

    def on_action_result(self, action_id, ok, error=""):
        self._start(self._result, ok, error)

    def _result(self, ev, ok, error):
        self._set_state(ev, "thinking")
        if ok:
            self._speak(ev, DONE)
        else:
            self._speak(ev, "That action failed, Sir: %s." % (str(error).strip().rstrip(".") or "no reason given"))

    def _utterance(self, ev, text):
        self._set_state(ev, "thinking")
        verdict, payload = self.confirmation.resolve(text)
        if verdict == "yes":  # spoken outcome comes with action_result
            session, body = payload
            self._emit(ev, {"type": "action", "id": uuid.uuid4().hex[:12], "session": session, "text": body})
            return
        if verdict == "cancel":
            self._speak(ev, CANCELLED)
            return
        snap = self._read()
        if snap is None:
            self._speak(ev, NO_STATUS)
            return
        names = [s["name"] for s in snap.get("sessions", [])]
        tell = actions.parse_tell(text, names)
        if tell:
            session, body = tell
            self.confirmation.set(session, body)
            self._speak(ev, "Tell %s to %s? Say yes to confirm, Sir." % (session, body))
            return
        tm = self._tm = {"t0": time.perf_counter(), "tts": [], "sentence": None, "audio": None,
                         "outcome": "spoke"}
        try:
            for item in self.router.ask(text, snap.get("text", "")):
                if ev.is_set():
                    tm["outcome"] = "cancelled"
                    return
                if item is brain.ESCALATE:
                    tm["outcome"] = "escalate"
                    self._escalate(ev, text, snap)
                    return
                if tm["sentence"] is None:
                    tm["sentence"] = time.perf_counter()
                if not self._speak(ev, item):
                    tm["outcome"] = "cancelled"
                    return
        finally:
            self._tm = None
            self._log_reply(tm)

    def _log_reply(self, tm):
        """One voice.log line per model reply: where the wait between question and voice goes."""
        def ms(t):
            return "-" if t is None else "%d" % ((t - tm["t0"]) * 1000)
        tts = tm["tts"]
        self._log("reply first_token_ms %s, first_sentence_ms %s, first_tts_ms %s, first_audio_ms %s, "
                  "total_ms %s, sentences %d, tts_ms %d, engine %s, outcome %s" % (
                      ms(getattr(self.router, "first_token_at", None)), ms(tm["sentence"]),
                      "%d" % (tts[0] * 1000) if tts else "-", ms(tm["audio"]), ms(time.perf_counter()),
                      len(tts), sum(tts) * 1000, getattr(self.tts, "engine", None) or "-", tm["outcome"]))

    def _escalate(self, ev, text, snap):
        if not self._speak(ev, HOLDING):
            return
        self.escalations += 1
        self._set_state(ev, "claude")
        answer = self.escalator.ask(text, snap.get("project_path"), snap.get("spend_tripped", False), cancel=ev)
        if ev.is_set() or answer is None:
            return
        self._speak_text(ev, answer)

    # ---- barge-in ----
    def on_playback(self, active):
        self._playback = bool(active)

    def on_speech(self, ms):
        if ms < BARGE_MS:
            return
        with self._lock:
            if not (self._state == "speaking" or self._playback):
                return
            self._ev.set()
            self._json({"type": "stop"})
            self._state = "idle"
            self._json({"type": "state", "state": "idle", "escalations": self.escalations})

    def cancel(self):
        with self._lock:
            self._ev.set()

    def join(self, timeout=None):
        t = self._thread
        if t is not None:
            t.join(timeout)
            return not t.is_alive()
        return True
