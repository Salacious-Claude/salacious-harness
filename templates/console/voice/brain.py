"""Jarvis brain: persona, streaming sentence splitter, local-model router.

Standard library only. The chat backend is an injected callable
chat(messages, model) -> iterable of text tokens; the default talks to Ollama.
"""
import json
import os
import re
import time
import urllib.request

OLLAMA_URL = os.environ.get("JARVIS_OLLAMA_URL") or "http://127.0.0.1:11434/api/chat"
MODEL = "hf.co/empero-ai/Qwen3.8-4B-Distill-GGUF:Q4_K_M"  # owner 2026-11-22: 4B distill, CPU mode
KEEP_ALIVE = "30m"
OPTIONS = {"num_gpu": 0}  # CPU mode: no layers on the GPU (VRAM stays free for ComfyUI/llama-qwen)
UNAVAILABLE = "The local model is unavailable, Sir."


class _Escalate:
    def __repr__(self):
        return "ESCALATE"


ESCALATE = _Escalate()  # verdict object, never a str, never spoken
_ESC_WORD = re.compile(r"\bescalat", re.I)  # ESCALATE, Escalating, escalation

PERSONA = (
    "You are Jarvis, a dry, courteous butler-style assistant for a developer's "
    "project console. Address the user as Sir. Speak in short plain sentences "
    "meant to be read aloud: no markdown, no lists, no code.\n"
    "Answer project status questions from the project snapshot below. Answer "
    "greetings, small talk and general questions yourself. If the snapshot lacks "
    "a detail, say so in one short sentence and stop: do not recite the snapshot. Only when Sir asks you to look into the "
    "project's code, files, tests or logs, reply with the single word ESCALATE "
    "and nothing else.\n\nPROJECT SNAPSHOT:\n"  # owner 2026-11-20: "Jarvis asks claude too much"
)

ABBREV = {"mr", "mrs", "ms", "dr", "st", "vs", "prof", "no", "approx", "e.g", "i.e"}


def build_messages(question, snapshot):
    return [
        {"role": "system", "content": PERSONA + (snapshot or "")},
        {"role": "user", "content": question},
    ]


def clean_markdown(text):
    text = re.sub(r"`+", "", text)
    text = re.sub(r"\*+|_{2,}", "", text)
    text = re.sub(r"(?m)^\s*#+\s*", "", text)
    text = re.sub(r"(?m)^\s*(?:[-+]|\d+\.)\s+", "", text)
    return re.sub(r"\s+", " ", text).strip()


class SentenceSplitter:
    """feed(token) -> completed sentences; flush() -> remainder."""

    def __init__(self):
        self.buf = ""

    def _find_end(self):
        b = self.buf
        for m in re.finditer(r"[.!?]+(?=\s)|\n", b):
            end = m.end()
            if b[m.start()] == "." and m.group() == ".":
                word = re.search(r"([A-Za-z.]+)$", b[: m.start()])
                prev = b[m.start() - 1] if m.start() else ""
                if word and word.group(1).lower() in ABBREV:
                    continue
                if prev.isdigit() and b[end:end + 1].isdigit():
                    continue
            return end
        return None

    def feed(self, token):
        self.buf += token
        out = []
        while True:
            end = self._find_end()
            if end is None:
                break
            s = clean_markdown(self.buf[:end])
            self.buf = self.buf[end:]
            if s:
                out.append(s)
        return out

    def flush(self):
        s = clean_markdown(self.buf)
        self.buf = ""
        return [s] if s else []


def ollama_chat(messages, model=MODEL, url=OLLAMA_URL, timeout=60):
    body = json.dumps({"model": model, "messages": messages, "stream": True,
                       "think": False, "keep_alive": KEEP_ALIVE,
                       "options": OPTIONS}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for line in resp:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            tok = (obj.get("message") or {}).get("content", "")
            if tok:
                yield tok
            if obj.get("done"):
                return


class Router:
    def __init__(self, chat=None, model=MODEL):
        self.chat = chat or ollama_chat
        self.model = model
        self.first_token_at = None  # perf_counter() of the first model token of the last ask

    def ask(self, question, snapshot):
        """Yield spoken sentences (str), or the single ESCALATE verdict."""
        splitter = SentenceSplitter()
        self.first_token_at = None
        try:
            def out(sentences):  # any sentence with an 'escalat...' word means ESCALATE, never spoken
                for s in sentences:
                    if _ESC_WORD.search(s):
                        yield ESCALATE
                        return True
                    yield s
                return False
            for tok in self.chat(build_messages(question, snapshot), self.model):
                if self.first_token_at is None:
                    self.first_token_at = time.perf_counter()
                if (yield from out(splitter.feed(tok))):
                    return
            yield from out(splitter.flush())
        except Exception:
            yield UNAVAILABLE
