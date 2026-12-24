"""Jarvis voice worker (V0 spike): microphone frames in, speech-activity endpointing, Whisper text out.

Started by the console backend with the voice venv (~/ai-shared/venvs/voice):
    python jarvis_voice.py [--model base.en]
The one-time token comes in env JARVIS_VOICE_TOKEN. The first stdout line is `PORT <n>`; logs go to stderr.
Wire protocol: docs/jarvis_voice_v0_plan.md "Wire protocol" in the project that runs the console.
"""
import argparse
import asyncio
import collections
import hmac
import json
import os
import sys
import time

import numpy as np

RATE = 16000
WINDOW = 512                 # Silero VAD window, 32 ms
CONTEXT = 64                 # Silero v6 context samples carried between windows
START_PROB = 0.5
END_PROB = 0.35
END_SILENCE_MS = 600
PREROLL_MS = 300
TAIL_MS = 200                # silence kept after the last speech window
MIN_SPEECH_MS = 250
CAP_MS = 30000
AUTH_TIMEOUT_S = 5
IDLE_EXIT_S = 60
MODELS_DIR = os.path.expanduser('~/ai-shared/models/whisper')

WIN_MS = WINDOW * 1000 / RATE
_vad_session = None
_whisper = None


def log(*parts):
    print(time.strftime('%H:%M:%S'), *parts, file=sys.stderr, flush=True)


def vad_session():
    """The bundled Silero VAD v6 ONNX session (onnxruntime), loaded once."""
    global _vad_session
    if _vad_session is None:
        from faster_whisper.vad import get_vad_model
        _vad_session = get_vad_model().session
    return _vad_session


def read_snapshot():
    """The console snapshot JSON from env JARVIS_SNAPSHOT; None when unset, missing or not JSON."""
    path = os.environ.get('JARVIS_SNAPSHOT')
    if not path:
        return None
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def default_make_talk(send_json, send_pcm, read_snap):
    """The real conversation controller: Router, Escalator, F5 + Piper TTS."""
    import actions
    import brain
    import talk
    import tts
    snap = os.environ.get('JARVIS_SNAPSHOT')
    state_dir = os.environ.get('HARNESS_STATE_DIR') or (os.path.dirname(os.path.abspath(snap)) if snap else None)
    counter = os.path.join(state_dir, 'jarvis_escalations.json') if state_dir else None
    return talk.Talk(brain.Router(), actions.Escalator(counter_path=counter),
                     tts.TTS(tts.F5Engine(), tts.PiperEngine()), read_snap, send_json, send_pcm, log=log)


def load_whisper(name: str):
    global _whisper
    from faster_whisper import WhisperModel
    _whisper = WhisperModel(name, device='cpu', compute_type='int8', download_root=MODELS_DIR)
    return _whisper


# Voice isolation before Whisper (owner 2026-12-10): inworld-ai/voice-isolator, Apache-2.0, pip
# inworld-voice-isolation. Off unless JARVIS_ISOLATE=1. It runs on each kept utterance (VAD still
# reads the raw microphone) and resamples 16 kHz in and out itself. JARVIS_ISOLATE_MODE picks the
# checkpoint: streaming (v1-realtime, default) or offline (v1). JARVIS_ISOLATE_DEVICE defaults to
# cpu, so the flag alone puts no load on the GPU.
ISOLATE_REPO = 'inworld/voice-isolator'
_isolator = None


def isolate_enabled() -> bool:
    return os.environ.get('JARVIS_ISOLATE') == '1'


def load_isolator():
    global _isolator
    from inworld.voice_isolation import VoiceIsolator
    mode = os.environ.get('JARVIS_ISOLATE_MODE', 'streaming')
    kw = {'lookahead_frames': 2} if mode == 'streaming' else {}
    _isolator = VoiceIsolator(ISOLATE_REPO, mode=mode, device=os.environ.get('JARVIS_ISOLATE_DEVICE', 'cpu'), **kw)
    return _isolator


def isolate_audio(audio: np.ndarray) -> np.ndarray:
    """The voice in 16 kHz mono float32 audio, same rate and length; noise and other sound removed."""
    if _isolator is None:
        load_isolator()
    out = np.asarray(_isolator.isolate(audio, RATE, output_sample_rate=RATE), np.float32).reshape(-1)
    if len(out) < len(audio):
        out = np.pad(out, (0, len(audio) - len(out)))
    return np.ascontiguousarray(out[:len(audio)])


def transcribe_default(pcm: bytes) -> tuple[str, int]:
    """Text of 16 kHz mono int16 PCM, and the milliseconds isolation (when on) and Whisper took."""
    if _whisper is None:
        load_whisper('base.en')
    t0 = time.perf_counter()
    audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    if isolate_enabled():
        audio = isolate_audio(audio)
    segments, _ = _whisper.transcribe(audio, language='en', beam_size=1, vad_filter=True,
                                      condition_on_previous_text=False)
    text = keep_text(list(segments), len(pcm) * 1000 // (2 * RATE))
    return text, int((time.perf_counter() - t0) * 1000)


# Whisper writes text into noise (owner 2026-11-20: Jarvis heard speech nobody said; voice.log had
# 222 chars from 1632 ms). Segments that look made up are dropped before Jarvis answers them.
MAX_NO_SPEECH = 0.6
MIN_LOGPROB = -1.0
MAX_COMPRESSION = 2.4
MAX_CHARS_PER_S = 25         # fast speech is about 15 characters a second
PHANTOMS = {'', 'you', 'thank you', 'thanks', 'thank you for watching', 'thanks for watching', 'bye',
            'okay', 'oh', 'hmm', 'um', 'uh', 'so', 'yeah', 'please subscribe'}


def keep_text(segments, audio_ms: int) -> str:
    """The text of the Whisper segments that look like real speech; '' when none do."""
    kept = [s.text for s in segments
            if s.no_speech_prob < MAX_NO_SPEECH and s.avg_logprob >= MIN_LOGPROB
            and s.compression_ratio <= MAX_COMPRESSION]
    text = ''.join(kept).strip()
    if len(text) > MAX_CHARS_PER_S * max(audio_ms, 1) / 1000:
        return ''
    if ' '.join(''.join(c if c.isalnum() or c == ' ' else ' ' for c in text.lower()).split()) in PHANTOMS:
        return ''
    return text


class Endpointer:
    """Streaming Silero VAD: turns a stream of PCM into utterances.

    feed() returns events: ('start', None) when speech begins; ('end', pcm) when about 600 ms of
    silence closes an utterance with at least 250 ms of speech; ('drop', None) when a shorter one
    closes; ('cap', pcm) when an utterance reaches 30 s and is closed at once.
    The bundled SileroVADModel.__call__ resets its state on every call, so the session is run here
    one window at a time with h, c and the context carried across calls.
    """

    def __init__(self):
        self.session = vad_session()
        self.h = np.zeros((1, 1, 128), np.float32)
        self.c = np.zeros((1, 1, 128), np.float32)
        self.context = np.zeros(CONTEXT, np.float32)
        self.pending = b''
        self.preroll = collections.deque(maxlen=int(PREROLL_MS / WIN_MS + 0.999))
        self.utterance = None        # list of window bytes while speaking
        self.speech_windows = 0
        self.silent_run = 0
        self.last_speech_len = 0     # windows in the utterance up to the last speech window

    def prob(self, win: np.ndarray) -> float:
        x = np.concatenate([self.context, win])[None, :]
        out, self.h, self.c = self.session.run(None, {'input': x, 'h': self.h, 'c': self.c})
        self.context = win[-CONTEXT:]
        return float(np.asarray(out).reshape(-1)[0])

    def feed(self, pcm: bytes) -> list:
        events = []
        self.pending += pcm
        step = 2 * WINDOW
        while len(self.pending) >= step:
            raw, self.pending = self.pending[:step], self.pending[step:]
            p = self.prob(np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0)
            if self.utterance is None:
                if p >= START_PROB:
                    self.utterance = list(self.preroll) + [raw]
                    self.preroll.clear()
                    self.speech_windows, self.silent_run = 1, 0
                    self.last_speech_len = len(self.utterance)
                    events.append(('start', None))
                else:
                    self.preroll.append(raw)
                continue
            self.utterance.append(raw)
            if p < END_PROB:
                self.silent_run += 1
            else:
                self.silent_run = 0
                self.speech_windows += 1
                self.last_speech_len = len(self.utterance)
            if len(self.utterance) * step >= 2 * RATE * CAP_MS // 1000:
                events.append(('cap', b''.join(self.utterance)[:2 * RATE * CAP_MS // 1000]))
                self.utterance = None
            elif self.silent_run * WIN_MS >= END_SILENCE_MS:
                keep = self.last_speech_len + int(TAIL_MS / WIN_MS)
                if self.speech_windows * WIN_MS >= MIN_SPEECH_MS:
                    events.append(('end', b''.join(self.utterance[:keep])))
                else:
                    events.append(('drop', None))
                self.utterance = None
        return events


class Worker:
    def __init__(self, token: str, model: str, make_talk=None, transcribe=None, make_endpointer=None):
        self.token = token
        self.model = model
        self.make_talk = make_talk or default_make_talk
        self.transcribe = transcribe or transcribe_default
        self.make_endpointer = make_endpointer or Endpointer
        self.client = None
        self.last_client = time.monotonic()
        self.stt_lock = asyncio.Lock()

    async def handler(self, ws):
        try:
            first = await asyncio.wait_for(ws.recv(), AUTH_TIMEOUT_S)
            msg = json.loads(first) if isinstance(first, str) else {}
        except (asyncio.TimeoutError, ValueError):
            msg = {}
        except Exception:
            return
        if msg.get('type') != 'auth' or not hmac.compare_digest(str(msg.get('token', '')), self.token):
            await ws.close(4401, 'bad token')
            return
        if self.client is not None:
            await ws.close(4409, 'busy')
            return
        self.client = ws
        log('client connected')
        ep = self.make_endpointer()
        tasks = set()
        loop = asyncio.get_running_loop()
        outq = asyncio.Queue()
        closed = False

        def put(item):
            if not closed:
                loop.call_soon_threadsafe(outq.put_nowait, item)

        async def writer():
            while True:
                item = await outq.get()
                try:
                    await ws.send(item)
                except Exception:
                    return

        talk = self.make_talk(lambda m: put(json.dumps(m)), lambda pcm: put(bytes(pcm)), read_snapshot)
        wtask = asyncio.create_task(writer())
        speech_ms = 0.0
        speaking = False
        try:
            await ws.send(json.dumps({'type': 'ready', 'model': self.model}))
            talk.tts.load_async()
            async for data in ws:
                if not isinstance(data, bytes):
                    try:
                        msg = json.loads(data)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    if msg.get('type') == 'playback':
                        talk.on_playback(bool(msg.get('active')))
                    elif msg.get('type') == 'action_result':
                        talk.on_action_result(msg.get('id'), bool(msg.get('ok')), msg.get('error', ''))
                    continue
                events = ep.feed(data)
                if speaking:
                    speech_ms += len(data) * 1000 / (2 * RATE)
                for kind, pcm in events:
                    if kind == 'start':
                        speaking, speech_ms = True, len(data) * 1000 / (2 * RATE)
                    else:
                        speaking, speech_ms = False, 0.0
                if speaking:
                    talk.on_speech(speech_ms)
                for kind, pcm in events:
                    if kind == 'start':
                        await ws.send(json.dumps({'type': 'vad', 'speaking': True}))
                    else:
                        await ws.send(json.dumps({'type': 'vad', 'speaking': False, 'kept': pcm is not None}))
                        if pcm is not None:
                            t = asyncio.create_task(self.reply(ws, pcm, kind == 'cap', talk))
                            tasks.add(t)
                            t.add_done_callback(tasks.discard)
        except Exception as e:
            if not type(e).__name__.startswith('ConnectionClosed'):
                log('client error', repr(e))
        finally:
            closed = True
            talk.cancel()
            wtask.cancel()
            for t in tasks:
                t.cancel()
            self.client = None
            self.last_client = time.monotonic()
            log('client gone')

    async def reply(self, ws, pcm: bytes, truncated: bool, talk=None):
        async with self.stt_lock:
            try:
                text, ms = await asyncio.to_thread(self.transcribe, pcm)
            except Exception as e:
                log('whisper error', repr(e))
                await ws.send(json.dumps({'type': 'error', 'message': 'whisper: %s' % e}))
                return
        if self.client is not ws:
            return
        out = {'type': 'stt', 'text': text, 'audio_ms': len(pcm) * 1000 // (2 * RATE), 'stt_ms': ms}
        if truncated:
            out['truncated'] = True
        await ws.send(json.dumps(out))
        if text and talk is not None:
            talk.on_utterance(text)
        log('stt %d chars, audio_ms %d, stt_ms %d %r' % (len(text), out['audio_ms'], ms, text[:80]))

    async def idle_watch(self, stop: asyncio.Future):
        while not stop.done():
            await asyncio.sleep(1)
            if self.client is None and time.monotonic() - self.last_client > IDLE_EXIT_S:
                log('no client for %d s, exiting' % IDLE_EXIT_S)
                stop.set_result(None)


async def main_async(args):
    from websockets.asyncio.server import serve
    token = os.environ.get('JARVIS_VOICE_TOKEN', '')
    if len(token) < 16:
        log('JARVIS_VOICE_TOKEN missing or short')
        sys.exit(2)
    t0 = time.perf_counter()
    load_whisper(args.model)
    vad_session()
    if isolate_enabled():
        load_isolator()
    log('models ready in %.1f s (%s%s)' % (time.perf_counter() - t0, args.model,
                                            ', voice isolation on' if isolate_enabled() else ''))
    worker = Worker(token, args.model)
    stop = asyncio.get_running_loop().create_future()
    async with serve(worker.handler, '127.0.0.1', 0, max_size=2 ** 16) as server:
        port = server.sockets[0].getsockname()[1]
        print('PORT %d' % port, flush=True)
        worker.last_client = time.monotonic()
        watch = asyncio.create_task(worker.idle_watch(stop))
        await stop
        watch.cancel()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--model', default='base.en')
    asyncio.run(main_async(ap.parse_args()))


if __name__ == '__main__':
    main()
