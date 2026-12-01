"""Tests for brain.py. No network, no GPU. Run: python3 test_brain.py"""
import ast
import os
import sys

import brain

HERE = os.path.dirname(os.path.abspath(__file__))


def run(tokens, snapshot="SNAP-TEXT", q="status?", fail_after=None):
    seen = {}

    def chat(messages, model):
        seen["messages"] = messages
        seen["model"] = model
        for i, t in enumerate(tokens):
            if fail_after is not None and i >= fail_after:
                raise RuntimeError("boom")
            yield t

    r = brain.Router(chat=chat)
    return list(r.ask(q, snapshot)), seen


def test_sentences_and_prompt():
    out, seen = run(["Two sess", "ions are open. ", "Codex is idle", ". Done"])
    assert out == ["Two sessions are open.", "Codex is idle.", "Done"], out
    blob = "\n".join(m["content"] for m in seen["messages"])
    assert "SNAP-TEXT" in blob and "ESCALATE" in blob
    assert seen["model"] == "hf.co/empero-ai/Qwen3.8-4B-Distill-GGUF:Q4_K_M"


def test_first_before_end():
    ended = []

    def chat(messages, model):
        yield "First one is here. "
        yield "Second"
        ended.append(1)

    it = brain.Router(chat=chat).ask("q", "s")
    assert next(it) == "First one is here."
    assert not ended, "first sentence must precede stream end"
    assert list(it) == ["Second"]


def test_escalate_split():
    for toks in (["ESC", "ALATE"], ["ES", "CAL", "ATE."], ["  escalate\n"], ["ESCALATE", " the rest"]):
        out, _ = run(toks)
        assert out == [brain.ESCALATE], (toks, out)
        assert all(not isinstance(x, str) for x in out)


def test_escalate_variants():
    # owner 2026-11-20: the model said "Escalating." and it was spoken, no Claude call.
    for toks in (["Escalating."], ["Escal", "ating, Sir."], ["ESCALATION"], ["I must escalate this, Sir."],
                 ["I will ", "escalate that to Claude, Sir. More text."]):
        out, _ = run(toks)
        assert out == [brain.ESCALATE], (toks, out)
    out, _ = run(["I am not certain, Sir. ", "ESCALATE"])
    assert out == ["I am not certain, Sir.", brain.ESCALATE], out


def test_escalate_prefix_not_false_positive():
    out, _ = run(["ESCAPE is a key, Sir."])
    assert out == ["ESCAPE is a key, Sir."], out
    out, _ = run(["ES", "CORT is ready."])
    assert out == ["ESCORT is ready."], out


def test_splitter_abbrev_decimal_markdown():
    out, _ = run(["Mr. Smith has 3.5 GB free. **Bold** and `code` and\n", "# head\n- item one. Next"])
    assert out[0] == "Mr. Smith has 3.5 GB free.", out
    joined = " ".join(out)
    assert "*" not in joined and "`" not in joined and "#" not in joined, out
    assert "Bold and code" in joined, out


def test_error_line():
    out, _ = run(["Hello there. ", "x"], fail_after=0)
    assert out == [brain.UNAVAILABLE] and "unavailable, Sir" in brain.UNAVAILABLE, out
    out, _ = run(["Partial words", " more"], fail_after=1)
    assert out[-1] == brain.UNAVAILABLE, out


def test_default_chat_is_ollama():
    import inspect
    src = inspect.getsource(brain)
    assert "127.0.0.1:11434/api/chat" in src and "hf.co/empero-ai/Qwen3.8-4B-Distill-GGUF:Q4_K_M" in src
    assert callable(brain.ollama_chat)


def test_stdlib_only():
    std = set(sys.stdlib_module_names)
    tree = ast.parse(open(os.path.join(HERE, "brain.py")).read())
    for n in ast.walk(tree):
        mods = []
        if isinstance(n, ast.Import):
            mods = [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.level == 0:
            mods = [n.module]
        for m in mods:
            assert m.split(".")[0] in std, m


def test_router_records_first_token_time():
    r = brain.Router(chat=lambda m, model: iter(["Hi", " Sir."]))
    assert r.first_token_at is None
    list(r.ask("hello", ""))
    assert isinstance(r.first_token_at, float)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("PASS test_brain")

# "Sir." ends a sentence: Jarvis says it often, so it must not delay the first TTS chunk.
from brain import SentenceSplitter as _S
_s=_S(); _o=list(_s.feed("Yes, Sir. The tests pass. "))
assert _o and _o[0].strip()=="Yes, Sir.", _o
