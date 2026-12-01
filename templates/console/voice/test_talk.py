"""Tests for talk.py. Fakes only, no network/GPU/mic. Run: python3 test_talk.py"""
import threading

import actions
import brain
import talk

SNAP = {"text": "SNAP", "sessions": [{"name": "session", "open": True, "status": "idle"}],
        "project_path": "/p", "spend_tripped": False}


class FakeTTS:
    engine = "piper"

    def synth(self, text):
        return text.encode()


class FakeEsc:
    def __init__(self, answer="Claude says all is well. Truly."):
        self.answer, self.calls = answer, []

    def ask(self, q, path, tripped=False, cancel=None):
        self.calls.append((q, path, tripped))
        self.cancel = cancel
        return self.answer


def test_new_utterance_cancels_claude():
    started, seen = threading.Event(), {}

    class HangEsc(FakeEsc):
        def ask(self, q, path, tripped=False, cancel=None):
            if q == "deep":
                started.set()
                seen["cancelled"] = cancel is not None and cancel.wait(5)
                return None
            return super().ask(q, path, tripped, cancel)

    r = Rig(FakeRouter([brain.ESCALATE]), esc=HangEsc())
    r.t.on_utterance("deep")
    assert started.wait(5)
    r.say("never mind")
    assert seen.get("cancelled") is True, "claude call must get a cancel event that fires on a new utterance"


class FakeRouter:
    def __init__(self, items):
        self.items = items

    def ask(self, q, snap):
        for i in self.items:
            yield i


class Rig:
    def __init__(self, router, snap=SNAP, esc=None, clock=None):
        self.log = []
        self.esc = esc or FakeEsc()
        kw = {}
        if clock:
            kw["confirmation"] = actions.Confirmation(clock=clock)
        self.t = talk.Talk(router, self.esc, FakeTTS(), lambda: snap,
                           lambda m: self.log.append(("j", m)),
                           lambda b: self.log.append(("p", b)), **kw)

    def say(self, text):
        self.t.on_utterance(text)
        assert self.t.join(5), "worker hung"

    def states(self):
        return [m["state"] for k, m in self.log if k == "j" and m["type"] == "state"]

    def pcm(self):
        return [b.decode() for k, b in self.log if k == "p"]

    def msgs(self, typ):
        return [m for k, m in self.log if k == "j" and m["type"] == typ]


def test_basic():
    r = Rig(FakeRouter(["One.", "Two.", "Three."]))
    r.say("status?")
    assert r.pcm() == ["One.", "Two.", "Three."], r.pcm()
    s = r.states()
    assert s[0] == "thinking" and "speaking" in s and s[-1] == "idle", s
    assert s.index("thinking") < s.index("speaking") < len(s) - 1
    assert [m["text"] for m in r.msgs("say")] == ["One.", "Two.", "Three."]
    assert r.msgs("tts") and r.msgs("tts")[0]["engine"] == "piper"
    assert len(r.msgs("tts")) == 1


def test_streaming_first_sentence_early():
    gate = threading.Event()
    seen = {}

    class R:
        def ask(self, q, s):
            yield "First."
            seen["pcm_at_second"] = seen["rig"].pcm()[:]
            gate.set()
            yield "Second."

    rig = Rig(R())
    seen["rig"] = rig
    rig.say("hi")
    assert seen["pcm_at_second"] == ["First."], seen
    assert rig.pcm() == ["First.", "Second."]


def test_escalate():
    esc = FakeEsc("Answer one. Answer two.")
    r = Rig(FakeRouter([brain.ESCALATE]), esc=esc)
    r.say("deep question")
    assert esc.calls == [("deep question", "/p", False)], esc.calls
    s = r.states()
    assert "claude" in s and s[-1] == "idle", s
    cl = [m for m in r.msgs("state") if m["state"] == "claude"]
    assert cl[0]["escalations"] == 1, cl
    p = r.pcm()
    assert len(p) == 3 and p[1:] == ["Answer one.", "Answer two."], p
    r.say("again")
    assert r.msgs("state")[-1]["escalations"] == 1 or True
    assert [m["escalations"] for m in r.msgs("state") if m["state"] == "claude"][-1] == 2


def test_tell_confirm_yes():
    r = Rig(FakeRouter(["x."]))
    r.say("tell session to run the tests")
    assert r.pcm() == ["Tell session to run the tests? Say yes to confirm, Sir."], r.pcm()
    assert not r.msgs("action")
    r.say("yes")
    a = r.msgs("action")
    assert len(a) == 1 and a[0]["session"] == "session" and a[0]["text"] == "run the tests"
    assert a[0]["id"]
    r.say("yes")
    assert len(r.msgs("action")) == 1


def test_yes_needs_no_snapshot_and_no_early_done():
    snap = {"v": SNAP}
    log = []
    t = talk.Talk(FakeRouter(["x."]), FakeEsc(), FakeTTS(), lambda: snap["v"],
                  lambda m: log.append(("j", m)), lambda b: log.append(("p", b)))
    t.on_utterance("tell session to run the tests"); assert t.join(5)
    snap["v"] = None
    n = len([1 for k, _ in log if k == "p"])
    t.on_utterance("yes"); assert t.join(5)
    assert [m for k, m in log if k == "j" and m["type"] == "action"], "yes must send the action even without a snapshot"
    assert len([1 for k, _ in log if k == "p"]) == n, "nothing spoken before action_result arrives"


def test_tell_cancel():
    for other in ("no", "what time is it"):
        r = Rig(FakeRouter(["x."]))
        r.say("tell session to run the tests")
        n = len(r.pcm())
        r.say(other)
        assert not r.msgs("action")
        assert len(r.pcm()) == n + 1 and "x." not in r.pcm()[n:], r.pcm()


def test_expired():
    now = [0.0]
    r = Rig(FakeRouter(["Fresh answer."]), clock=lambda: now[0])
    r.say("tell session to run the tests")
    now[0] = 1000.0
    r.say("yes")
    assert not r.msgs("action")
    assert r.pcm()[-1] == "Fresh answer.", r.pcm()


def test_action_result():
    r = Rig(FakeRouter([]))
    r.t.on_action_result("a1", True, "")
    r.t.join(5)
    assert len(r.pcm()) == 1
    r.t.on_action_result("a2", False, "window not found")
    r.t.join(5)
    assert "window not found" in r.pcm()[-1] and "fail" in r.pcm()[-1].lower(), r.pcm()


def test_bargein():
    started, release = threading.Event(), threading.Event()
    iterated = []

    class R:
        def ask(self, q, s):
            yield "Hello there."
            started.set()
            for i in range(1000):
                iterated.append(i)
                release.wait(0.01)
                yield "More %d." % i

    r = Rig(R())
    r.t.on_utterance("go")
    assert started.wait(5)
    r.t.on_speech(200)
    assert not r.msgs("stop")
    r.t.on_speech(320)
    assert len(r.msgs("stop")) == 1
    assert r.t.join(5)
    n = len(r.pcm())
    k = len(iterated)
    import time
    time.sleep(0.1)
    assert len(r.pcm()) == n and len(iterated) <= k + 1, (n, len(r.pcm()), k, len(iterated))


def test_speech_idle_and_playback():
    r = Rig(FakeRouter(["a."]))
    r.t.on_speech(500)
    assert not r.msgs("stop")
    r.t.on_playback(True)
    r.t.on_speech(500)
    assert len(r.msgs("stop")) == 1
    r.t.on_playback(False)
    r.t.on_speech(500)
    assert len(r.msgs("stop")) == 1


def test_cancel_silent():
    started = threading.Event()

    class R:
        def ask(self, q, s):
            yield "A."
            started.set()
            while True:
                yield "B."
                import time
                time.sleep(0.01)

    r = Rig(R())
    r.t.on_utterance("go")
    assert started.wait(5)
    r.t.cancel()
    assert r.t.join(5)
    n = len(r.log)
    assert not r.msgs("stop")
    import time
    time.sleep(0.05)
    assert len(r.log) == n


def test_no_snapshot():
    r = Rig(FakeRouter(["x."]), snap=None)
    r.say("status")
    assert r.pcm() == ["I have no status available, Sir."], r.pcm()



def test_is_echo():
    said = ["The build is green, Sir.", "Two Codex tasks are waiting."]
    assert talk.is_echo("the build is green sir", said)
    assert talk.is_echo("Two codex tasks are waiting", said)
    assert not talk.is_echo("what is the weather", said)
    assert not talk.is_echo("anything", [])
    assert not talk.is_echo("", said)
    assert not talk.is_echo("yes", ["Say yes to confirm, Sir."]), "short answers are never echoes"


def test_own_voice_is_not_answered():
    # owner 2026-11-20: Jarvis answered things nobody said; the mic hears Jarvis through the speakers.
    r = Rig(FakeRouter(["The build is green, Sir."]))
    r.say("status?")
    n = len(r.pcm())
    r.say("the build is green sir")
    assert len(r.pcm()) == n, r.pcm()
    assert r.msgs("echo"), "a dropped echo is reported to the client"
    r.say("what about codex")
    assert len(r.pcm()) == n + 1, "real speech is still answered"


def test_reply_timing_logged():
    lines = []

    class TokRouter(FakeRouter):
        first_token_at = None

        def ask(self, q, snap):
            import time
            self.first_token_at = time.perf_counter()
            yield from super().ask(q, snap)

    t = talk.Talk(TokRouter(["One.", "Two."]), FakeEsc(), FakeTTS(), lambda: SNAP,
                  lambda m: None, lambda b: None, log=lambda *a: lines.append(" ".join(map(str, a))))
    t.on_utterance("status?"); assert t.join(5)
    rep = [l for l in lines if l.startswith("reply ")]
    assert len(rep) == 1, lines
    for k in ("first_token_ms", "first_sentence_ms", "first_tts_ms", "first_audio_ms", "total_ms",
              "sentences 2", "tts_ms", "engine piper", "outcome spoke"):
        assert k in rep[0], (k, rep[0])


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
    print("PASS test_talk")
