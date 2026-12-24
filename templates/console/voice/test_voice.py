"""Tests for the Jarvis voice worker (V0 spike). Run with the voice venv:
~/ai-shared/venvs/voice/bin/python -m unittest test_voice -v
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import wave

import numpy as np
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
REF = os.path.expanduser('~/ai-shared/voice/jarvis_ref.wav')
TOKEN = 'test-token-0123456789abcdefghijklmnop'
MODEL = os.environ.get('JARVIS_TEST_MODEL', 'base.en')
V0_TYPES = ('vad', 'stt', 'error', 'ready')
FRAME = 640  # bytes: 320 int16 samples, 20 ms at 16 kHz


def load_ref16() -> bytes:
    """The reference clip as 16 kHz mono int16 bytes."""
    with wave.open(REF, 'rb') as w:
        sr = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32)
    n = int(len(x) * 16000 / sr)
    y = np.interp(np.arange(n) * sr / 16000, np.arange(len(x)), x)
    return np.clip(y, -32767, 32767).astype(np.int16).tobytes()


def zeros(seconds: float) -> bytes:
    return bytes(2 * int(16000 * seconds))


def noise(seconds: float, dbfs: float) -> bytes:
    rng = np.random.default_rng(1)
    amp = 32767 * 10 ** (dbfs / 20)
    return (rng.standard_normal(int(16000 * seconds)) * amp).astype(np.int16).tobytes()


def frames(pcm: bytes):
    for i in range(0, len(pcm) - len(pcm) % FRAME, FRAME):
        yield pcm[i:i + FRAME]


class WorkerTests(unittest.TestCase):
    """Against a real worker process on a random port."""

    @classmethod
    def setUpClass(cls):
        cls.ref = load_ref16()
        cls.log = tempfile.NamedTemporaryFile('w+', suffix='.log', delete=False)
        env = dict(os.environ, JARVIS_VOICE_TOKEN=TOKEN)
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, 'jarvis_voice.py'), '--model', MODEL],
            stdout=subprocess.PIPE, stderr=cls.log, env=env, text=True)
        t0 = time.time()
        line = cls.proc.stdout.readline().strip()
        if not line.startswith('PORT '):
            cls.proc.kill()
            raise RuntimeError('worker gave no PORT line: %r' % line)
        cls.port = int(line.split()[1])
        print('\nworker start to PORT: %.1f s (%s)' % (time.time() - t0, MODEL), file=sys.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(5)
        os.unlink(cls.log.name)

    def run_async(self, coro):
        return asyncio.run(asyncio.wait_for(coro, 60))

    async def client(self, token=TOKEN):
        ws = await connect('ws://127.0.0.1:%d' % self.port, max_size=None)
        await ws.send(json.dumps({'type': 'auth', 'token': token}))
        return ws

    async def collect(self, ws, quiet: float):
        """JSON messages until nothing arrives for `quiet` seconds."""
        out = []
        while True:
            try:
                msg = await asyncio.wait_for(ws.recv(), quiet)
            except asyncio.TimeoutError:
                return out
            if isinstance(msg, bytes):
                continue            # spoken reply audio from the V1 Talk
            m = json.loads(msg)
            if m['type'] in V0_TYPES:   # state / say / tts come from the V1 Talk
                out.append(m)

    async def send_pcm(self, ws, pcm):
        for f in frames(pcm):
            await ws.send(f)

    def test_transcribes_reference(self):
        async def go():
            ws = await self.client()
            ready = json.loads(await ws.recv())
            self.assertEqual(ready, {'type': 'ready', 'model': MODEL})
            await self.send_pcm(ws, zeros(0.5) + self.ref + zeros(1.0))
            got = []
            while not any(m['type'] == 'stt' for m in got):
                m = await ws.recv()
                if not isinstance(m, bytes) and json.loads(m)['type'] in V0_TYPES:
                    got.append(json.loads(m))
            got += await self.collect(ws, 1.0)
            await ws.close()
            return got
        got = self.run_async(go())
        kinds = [(m['type'], m.get('speaking')) for m in got]
        self.assertEqual(kinds, [('vad', True), ('vad', False), ('stt', None)], got)
        self.assertIs(got[1].get('kept'), True, got)
        stt = got[2]
        text = stt['text'].lower()
        self.assertIn('good evening, sir', text)
        # small.en and large-v3-turbo hear the owner's "cause" as "cores": check the phrase up to it.
        self.assertIn("i've isolated the", text)
        self.assertTrue(10000 <= stt['audio_ms'] <= 11400, stt)
        print('\nreference stt_ms %d, audio_ms %d (%s)' % (stt['stt_ms'], stt['audio_ms'], MODEL),
              file=sys.stderr)

    def test_blip_vad_not_kept(self):
        # A start that closes under 250 ms of speech tells the client no stt follows.
        async def go():
            ws = await self.client()
            await ws.recv()
            await self.send_pcm(ws, zeros(0.5) + self.ref[2 * 24000:2 * 28800] + zeros(1.2))
            got = await self.collect(ws, 1.0)
            await ws.close()
            return got
        self.assertEqual(self.run_async(go()), [{'type': 'vad', 'speaking': True},
                                                {'type': 'vad', 'speaking': False, 'kept': False}])

    def test_bad_token_closed(self):
        async def go():
            ws = await self.client('wrong')
            with self.assertRaises(ConnectionClosed) as cm:
                await ws.recv()
            return cm.exception.rcvd.code
        self.assertEqual(self.run_async(go()), 4401)

    def test_second_client_refused(self):
        async def go():
            first = await self.client()
            await first.recv()
            second = await self.client()
            with self.assertRaises(ConnectionClosed) as cm:
                await second.recv()
            code = cm.exception.rcvd.code
            await first.close()
            await asyncio.sleep(0.2)
            third = await self.client()
            ready = json.loads(await third.recv())
            await third.close()
            return code, ready['type']
        self.assertEqual(self.run_async(go()), (4409, 'ready'))

    def test_silence_gives_nothing(self):
        async def go():
            ws = await self.client()
            await ws.recv()
            await self.send_pcm(ws, zeros(3) + noise(3, -40))
            got = await self.collect(ws, 1.0)
            await ws.close()
            return got
        self.assertEqual(self.run_async(go()), [])

    def test_disconnect_mid_utterance(self):
        async def go():
            ws = await self.client()
            await ws.recv()
            await self.send_pcm(ws, self.ref[:2 * 16000 * 3])
            await ws.close()
            await asyncio.sleep(1.5)
            ws = await self.client()
            await ws.recv()
            await self.send_pcm(ws, zeros(2))
            got = await self.collect(ws, 1.0)
            await ws.close()
            return got
        self.assertEqual(self.run_async(go()), [])
        self.log.seek(0)
        self.assertNotIn('stt ', self.log.read().replace('stt_ms', ''))


class EndpointerTests(unittest.TestCase):
    """The VAD endpointer in process, no socket."""

    @classmethod
    def setUpClass(cls):
        import jarvis_voice
        cls.jv = jarvis_voice
        cls.ref = load_ref16()

    def kinds(self, pcm, chunk=FRAME):
        ep = self.jv.Endpointer()
        events = []
        for i in range(0, len(pcm), chunk):
            events += ep.feed(pcm[i:i + chunk])
        return events

    def test_endpointer_splits_on_pause(self):
        ev = self.kinds(self.ref + zeros(1) + self.ref + zeros(1))
        self.assertEqual([k for k, _ in ev], ['start', 'end', 'start', 'end'])

    def test_short_blip_dropped(self):
        # 0.3 s of speech from inside "All systems are online" (1.5 s into the clip): VAD
        # starts, but under 250 ms of it counts as speech, so it is dropped with no utterance.
        blip = self.ref[2 * 24000:2 * 28800]
        ev = self.kinds(zeros(0.5) + blip + zeros(1))
        self.assertEqual([k for k, _ in ev], ['start', 'drop'])

    def test_cap_30s(self):
        ev = self.kinds(self.ref * 3)
        caps = [pcm for k, pcm in ev if k == 'cap']
        self.assertEqual(len(caps), 1, [k for k, _ in ev])
        self.assertEqual(len(caps[0]), 2 * 16000 * 30)
        self.assertNotIn('end', [k for k, _ in ev[:ev.index(('cap', caps[0]))]])


class PhantomFilterTests(unittest.TestCase):
    """keep_text drops what Whisper makes up from noise (owner 2026-11-20: "Im not saying anythign
    and its just constantly hallucinating that im saying stuff"; voice.log had 222 chars from 1632 ms)."""

    @classmethod
    def setUpClass(cls):
        import jarvis_voice
        cls.jv = jarvis_voice

    def seg(self, text, nsp=0.05, lp=-0.3, cr=1.2):
        from types import SimpleNamespace
        return SimpleNamespace(text=text, no_speech_prob=nsp, avg_logprob=lp, compression_ratio=cr)

    def test_real_speech_kept(self):
        self.assertEqual(self.jv.keep_text([self.seg(' What is the status?')], 1800), 'What is the status?')

    def test_too_fast_for_the_audio_dropped(self):
        self.assertEqual(self.jv.keep_text([self.seg(' word' * 44)], 1632), '')

    def test_no_speech_segment_dropped(self):
        segs = [self.seg(' Hello Jarvis.'), self.seg(' and then the market fell', nsp=0.8, lp=-1.2)]
        self.assertEqual(self.jv.keep_text(segs, 3000), 'Hello Jarvis.')

    def test_low_confidence_and_repetition_dropped(self):
        self.assertEqual(self.jv.keep_text([self.seg(' maybe a cat', lp=-1.4)], 1500), '')
        self.assertEqual(self.jv.keep_text([self.seg(' go go go go', cr=2.8)], 1500), '')

    def test_stock_phantom_phrases_dropped(self):
        for t in (' Thank you.', ' Thanks for watching!', ' you', ' Bye.', ' ...'):
            self.assertEqual(self.jv.keep_text([self.seg(t)], 1200), '', t)


class IsolateTests(unittest.TestCase):
    """JARVIS_ISOLATE=1 runs each kept utterance through the voice isolator before Whisper (owner 2026-12-10)."""

    @classmethod
    def setUpClass(cls):
        import jarvis_voice
        cls.jv = jarvis_voice

    def setUp(self):
        self.saved = (self.jv._isolator, self.jv._whisper, os.environ.get('JARVIS_ISOLATE'))
        self.calls = []
        test = self

        class FakeIsolator:
            def isolate(self, audio, sample_rate, output_sample_rate=None):
                test.calls.append((len(audio), sample_rate, output_sample_rate))
                return np.zeros(len(audio) - 3, np.float32)     # a few samples short, as resampling can be

        class FakeWhisper:
            def transcribe(self, audio, **kw):
                test.heard = audio
                return [], None

        self.jv._isolator, self.jv._whisper = FakeIsolator(), FakeWhisper()

    def tearDown(self):
        self.jv._isolator, self.jv._whisper, flag = self.saved
        if flag is None:
            os.environ.pop('JARVIS_ISOLATE', None)
        else:
            os.environ['JARVIS_ISOLATE'] = flag

    def test_off_by_default(self):
        os.environ.pop('JARVIS_ISOLATE', None)
        pcm = (np.ones(1600, np.int16) * 1000).tobytes()
        self.jv.transcribe_default(pcm)
        self.assertEqual(self.calls, [])
        self.assertGreater(float(self.heard.max()), 0.0)

    def test_on_isolates_before_whisper_at_16k_same_length(self):
        os.environ['JARVIS_ISOLATE'] = '1'
        pcm = (np.ones(1600, np.int16) * 1000).tobytes()
        self.jv.transcribe_default(pcm)
        self.assertEqual(self.calls, [(1600, 16000, 16000)])
        self.assertEqual(len(self.heard), 1600)
        self.assertEqual(self.heard.dtype, np.float32)
        self.assertEqual(float(abs(self.heard).max()), 0.0)


SIBLINGS = ['test_brain.py', 'test_actions.py', 'test_tts.py', 'test_talk.py']


class SiblingSuites(unittest.TestCase):
    def test_sibling_suites_pass(self):
        for name in SIBLINGS:
            r = subprocess.run([sys.executable, os.path.join(HERE, name)], cwd=HERE,
                               capture_output=True, text=True, timeout=300)
            self.assertEqual(r.returncode, 0, '%s\n%s' % (name, r.stderr[-1500:]))


class FakeEp:
    """Scripted endpointer: a chunk starting b'S' is speech, b'E' closes the utterance."""

    def __init__(self):
        self.speaking = False

    def feed(self, pcm):
        if pcm[:1] == b'S' and not self.speaking:
            self.speaking = True
            return [('start', None)]
        if pcm[:1] == b'E' and self.speaking:
            self.speaking = False
            return [('end', pcm)]
        return []


class FakeRouter:
    def ask(self, question, snapshot_text):
        return iter(['All systems nominal, Sir.'])


class FakeTTS:
    engine = 'piper'

    def __init__(self):
        self.loaded = 0

    def load_async(self):
        self.loaded += 1

    def synth(self, text):
        return b'\x01\x00' * 480


class SessionTests(unittest.TestCase):
    """Real local WebSocket server, in process, with fake stt / router / tts (no models)."""

    def setUp(self):
        import jarvis_voice
        import talk
        self.jv, self.talk_mod = jarvis_voice, talk
        self.talks, self.tts = [], FakeTTS()
        self.saved = os.environ.get('JARVIS_SNAPSHOT')
        os.environ.pop('JARVIS_SNAPSHOT', None)

    def tearDown(self):
        os.environ.pop('JARVIS_SNAPSHOT', None)
        if self.saved is not None:
            os.environ['JARVIS_SNAPSHOT'] = self.saved

    def make_talk(self, send_json, send_pcm, read_snapshot):
        class Spy(self.talk_mod.Talk):
            cancels = 0

            def cancel(inner):
                Spy.cancels += 1
                super().cancel()
        t = Spy(FakeRouter(), object(), self.tts, read_snapshot, send_json, send_pcm)
        self.talks.append(t)
        return t

    def session(self, coro_fn):
        async def go():
            from websockets.asyncio.server import serve
            w = self.jv.Worker(TOKEN, 'fake', make_talk=self.make_talk,
                               transcribe=lambda pcm: ('what is the status', 3),
                               make_endpointer=FakeEp)
            async with serve(w.handler, '127.0.0.1', 0) as server:
                port = server.sockets[0].getsockname()[1]
                ws = await connect('ws://127.0.0.1:%d' % port, max_size=None)
                await ws.send(json.dumps({'type': 'auth', 'token': TOKEN}))
                assert json.loads(await ws.recv())['type'] == 'ready'
                return await coro_fn(ws, w)
        return asyncio.run(asyncio.wait_for(go(), 20))

    @staticmethod
    async def until(ws, pred, timeout=5):
        got = []
        async def loop():
            while True:
                m = await ws.recv()
                got.append(m)
                if pred(got):
                    return
        try:
            await asyncio.wait_for(loop(), timeout)
        except asyncio.TimeoutError:
            pass
        return got

    @staticmethod
    async def speak_utterance(ws, n=20):
        for _ in range(n):
            await ws.send(b'S' + bytes(639))
        await ws.send(b'E' + bytes(639))

    def test_utterance_to_say_and_pcm(self):
        snap = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        json.dump({'text': 'all fine', 'sessions': []}, snap)
        snap.close()
        os.environ['JARVIS_SNAPSHOT'] = snap.name

        async def go(ws, w):
            await self.speak_utterance(ws)
            return await self.until(ws, lambda g: any(isinstance(m, bytes) for m in g)
                                    and any(isinstance(m, str) and '"idle"' in m for m in g))
        got = self.session(go)
        os.unlink(snap.name)
        js = [json.loads(m) for m in got if isinstance(m, str)]
        types = [m['type'] for m in js]
        self.assertIn('stt', types)
        self.assertIn('state', types)
        says = [m for m in js if m['type'] == 'say']
        self.assertEqual(says[0]['text'], 'All systems nominal, Sir.')
        self.assertTrue(any(m == b'\x01\x00' * 480 for m in got if isinstance(m, bytes)))
        self.assertEqual(self.tts.loaded, 1)

    def test_no_snapshot_env_speaks_no_status(self):
        async def go(ws, w):
            await self.speak_utterance(ws)
            return await self.until(ws, lambda g: any(isinstance(m, bytes) for m in g))
        got = self.session(go)
        says = [json.loads(m)['text'] for m in got if isinstance(m, str) and '"say"' in m]
        self.assertEqual(says, [self.talk_mod.NO_STATUS])

    def test_missing_and_bad_snapshot_is_none(self):
        os.environ['JARVIS_SNAPSHOT'] = '/nonexistent/snap.json'
        self.assertIsNone(self.jv.read_snapshot())
        bad = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        bad.write('{nope')
        bad.close()
        os.environ['JARVIS_SNAPSHOT'] = bad.name
        self.assertIsNone(self.jv.read_snapshot())
        os.unlink(bad.name)
        os.environ.pop('JARVIS_SNAPSHOT')
        self.assertIsNone(self.jv.read_snapshot())

    def test_barge_in_stop_while_playback(self):
        async def go(ws, w):
            await ws.send(json.dumps({'type': 'playback', 'active': True}))
            await asyncio.sleep(0.1)
            for _ in range(20):          # 400 ms of speech, no end
                await ws.send(b'S' + bytes(639))
            return await self.until(ws, lambda g: any(isinstance(m, str) and '"stop"' in m for m in g))
        got = self.session(go)
        self.assertIn('stop', [json.loads(m)['type'] for m in got if isinstance(m, str)])

    def test_disconnect_cancels_talk(self):
        async def go(ws, w):
            await ws.send(json.dumps({'type': 'playback', 'active': False}))
            await ws.close()
            for _ in range(50):
                await asyncio.sleep(0.05)
                if self.talks and type(self.talks[0]).cancels:
                    break
        self.session(go)
        self.assertEqual(len(self.talks), 1)
        self.assertGreaterEqual(type(self.talks[0]).cancels, 1)

    def test_action_result_spoken(self):
        async def go(ws, w):
            await ws.send(json.dumps({'type': 'action_result', 'id': 'x', 'ok': True}))
            return await self.until(ws, lambda g: any(isinstance(m, bytes) for m in g))
        got = self.session(go)
        says = [json.loads(m)['text'] for m in got if isinstance(m, str) and '"say"' in m]
        self.assertEqual(says, [self.talk_mod.DONE])


if __name__ == '__main__':
    unittest.main()
