"""Deterministic document duplicate detection, caching, and loss checks."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile

__all__ = ["units", "build_index", "load_cache", "save_cache", "hard_tokens", "lost_tokens", "covered"]


def _load_doc_checks():
    spec = importlib.util.spec_from_file_location("doc_checks", Path(__file__).resolve().parent / "doc_checks.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_doc_checks = _load_doc_checks()

_MIN_UNIT_NORM_LEN = 80
_SHINGLE_SIZE = 8
_NEAR_JACCARD_MIN = 0.8

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]|$)")
_BULLET_RE = re.compile(r"^([ ]*)(?:[-*+]|\d+\.)[ \t]+")
_NORM_STRIP_RE = re.compile(r"[*_#>`]")
_WS_RE = re.compile(r"\s+")

_INLINE_CODE_RE = re.compile(r"(`+)([^`\n]+?)\1")
_URL_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"'`)\]]+|mailto:[^\s<>\"'`)\]]+)", re.IGNORECASE)
_DATE_RE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_PATH_CAND_RE = re.compile(r"(?<![A-Za-z0-9._@/~-])(?:~/|/)?[A-Za-z0-9._@-]+(?:/[A-Za-z0-9._@-]+)+")
_DOT_SUFFIX_RE = re.compile(r"^\.[A-Za-z][A-Za-z0-9]{0,15}$")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_LINES_RANGE_RE = re.compile(r"^\s*(\d+)(?:\s*-\s*(\d+))?\s*$")


class _CliError(Exception):
    pass


def _fence_states(lines):
    states, fence = [], None
    for line in lines:
        if fence is None:
            m = _FENCE_OPEN_RE.match(line)
            if m and (m.group(1)[0] == "~" or "`" not in m.group(2)):
                fence = (m.group(1)[0], len(m.group(1)))
                states.append(True)
                continue
            states.append(False)
        else:
            states.append(True)
            fchar, flen = fence
            if re.match(r"^[ ]{0,3}" + re.escape(fchar) + r"{" + str(flen) + r",}[ \t]*$", line):
                fence = None
    return states


def _normalize_unit(text, is_bullet):
    if is_bullet:
        text = _BULLET_RE.sub("", text, count=1)
    return _WS_RE.sub(" ", _NORM_STRIP_RE.sub("", text).lower()).strip()


def _fmt_lines(start, end):
    return str(start) if start == end else f"{start}-{end}"


def _norm_rel(path):
    return PurePosixPath(path.replace("\\", "/")).as_posix()


def units(text, path):
    """Extract paragraph and bullet units (>=80 normalized chars) outside fences."""
    if not text:
        return []
    lines = text.splitlines()
    fences = _fence_states(lines)
    out, cur = [], None

    def flush():
        nonlocal cur
        if cur is None:
            return
        raw = "\n".join(cur["lines"])
        norm = _normalize_unit(raw, cur["kind"] == "bullet")
        if len(norm) >= _MIN_UNIT_NORM_LEN:
            out.append({"path": path, "start": cur["start"], "end": cur["end"], "text": raw, "norm": norm})
        cur = None

    for idx, line in enumerate(lines):
        lineno = idx + 1
        if fences[idx] or not line.strip() or _HEADING_RE.match(line):
            flush()
            continue
        bmatch = _BULLET_RE.match(line)
        if bmatch:
            flush()
            cur = {"kind": "bullet", "indent": len(bmatch.group(1)), "start": lineno, "end": lineno, "lines": [line]}
        elif cur is not None and cur["kind"] == "para":
            cur["lines"].append(line)
            cur["end"] = lineno
        elif cur is not None and cur["kind"] == "bullet":
            expanded = line.expandtabs(4)
            if len(expanded) - len(expanded.lstrip(" ")) > cur["indent"]:
                cur["lines"].append(line)
                cur["end"] = lineno
            else:
                flush()
                cur = {"kind": "para", "indent": 0, "start": lineno, "end": lineno, "lines": [line]}
        else:
            cur = {"kind": "para", "indent": 0, "start": lineno, "end": lineno, "lines": [line]}
    flush()
    return out


def _shingles(norm):
    words = norm.split()
    if len(words) < _SHINGLE_SIZE:
        return set()
    return {
        hashlib.sha1(" ".join(words[i : i + _SHINGLE_SIZE]).encode("utf-8")).digest()
        for i in range(len(words) - _SHINGLE_SIZE + 1)
    }


def build_index(docs):
    """Build exact and near duplicate index across [(path, text), ...]."""
    all_units = [u for path, text in docs for u in units(text, path)]
    refs = [{"path": u["path"], "lines": _fmt_lines(u["start"], u["end"])} for u in all_units]

    by_sha = {}
    for idx, u in enumerate(all_units):
        by_sha.setdefault(hashlib.sha1(u["norm"].encode("utf-8")).hexdigest(), []).append(idx)

    exact_pairs, exact_entries = set(), []
    for sha, ids in by_sha.items():
        for i, a_id in enumerate(ids):
            for b_id in ids[i + 1 :]:
                exact_pairs.add((a_id, b_id))
                exact_entries.append((a_id, b_id, sha))
    exact_entries.sort(key=lambda item: (item[0], item[1]))
    exact = [{"sha": sha, "a": dict(refs[a]), "b": dict(refs[b])} for a, b, sha in exact_entries]

    shingle_sets = [_shingles(u["norm"]) for u in all_units]
    buckets = {}
    for idx, sset in enumerate(shingle_sets):
        for sh in sset:
            buckets.setdefault(sh, []).append(idx)

    candidates = set()
    for ids in buckets.values():
        for i, a_id in enumerate(ids):
            for b_id in ids[i + 1 :]:
                pair = (a_id, b_id) if a_id < b_id else (b_id, a_id)
                if pair not in exact_pairs:
                    candidates.add(pair)

    near = []
    for a_id, b_id in sorted(candidates):
        sa, sb = shingle_sets[a_id], shingle_sets[b_id]
        inter = len(sa & sb)
        union = len(sa) + len(sb) - inter
        if union and (inter / union) >= _NEAR_JACCARD_MIN:
            near.append({"jaccard": round(inter / union, 3), "a": dict(refs[a_id]), "b": dict(refs[b_id])})
    return {"exact": exact, "near": near}


def load_cache(state_dir, key):
    """Load cached index if present and key matches."""
    try:
        data = json.loads((Path(state_dir) / "dupes_index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("key") != list(key):
        return None
    return data["index"] if isinstance(data.get("index"), dict) else None


def save_cache(state_dir, key, index):
    """Atomically write cached index to state_dir/dupes_index.json."""
    state_path = Path(state_dir)
    state_path.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=state_path, prefix=".dupes_index.", suffix=".tmp", delete=False
        ) as tmp:
            tmp_path = tmp.name
            json.dump({"key": list(key), "index": index}, tmp)
            tmp.flush()
        os.replace(tmp_path, state_path / "dupes_index.json")
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _blank_spans(text, spans):
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for idx in range(start, end):
            chars[idx] = " "
    return "".join(chars)


def hard_tokens(text):
    """Extract URLs, ISO dates, backticked spans, repo-like paths, and standalone numbers."""
    if not text:
        return set()
    tokens = {m.group(2).strip() for m in _INLINE_CODE_RE.finditer(text) if m.group(2).strip()}

    url_spans = []
    for m in _URL_RE.finditer(text):
        cleaned = m.group(0).rstrip(".,;:!?")
        if cleaned:
            tokens.add(cleaned)
            url_spans.append((m.start(), m.start() + len(cleaned)))

    no_urls = _blank_spans(text, url_spans)
    path_spans = []
    for m in _PATH_CAND_RE.finditer(no_urls):
        cleaned = m.group(0).rstrip(".")
        if "/" not in cleaned:
            continue
        base = cleaned.rsplit("/", 1)[-1]
        dot = base.rfind(".")
        if dot > 0 and _DOT_SUFFIX_RE.match(base[dot:]):
            tokens.add(cleaned)
            path_spans.append((m.start(), m.start() + len(cleaned)))

    date_spans = []
    for m in _DATE_RE.finditer(no_urls):
        tokens.add(m.group(0))
        date_spans.append((m.start(), m.end()))

    for m in _NUMBER_RE.finditer(_blank_spans(no_urls, path_spans + date_spans)):
        tokens.add(m.group(0))
    return tokens


def lost_tokens(removed, preserved, suggestion=""):
    """Return sorted hard_tokens(removed) missing from both preserved and suggestion."""
    pres, sugg = preserved or "", suggestion or ""
    return sorted(tok for tok in hard_tokens(removed) if tok not in pres and tok not in sugg)


def covered(removed, preserved, suggestion=""):
    """Return True when all hard_tokens(removed) appear in preserved or suggestion."""
    return not lost_tokens(removed, preserved, suggestion)


def _parse_lines(spec):
    if isinstance(spec, int) and not isinstance(spec, bool):
        return (spec, spec)
    if not isinstance(spec, str):
        return None
    m = _LINES_RANGE_RE.match(spec)
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2)) if m.group(2) else int(m.group(1))
    return (start, end) if start <= end else (end, start)


def _extract_waivers(proposal):
    if not isinstance(proposal, dict) or proposal.get("kind") != "stale" or not isinstance(proposal.get("removes"), list):
        return []
    waivers = []
    for entry in proposal["removes"]:
        if isinstance(entry, dict):
            rel, rng = entry.get("path"), _parse_lines(entry.get("lines"))
            if isinstance(rel, str) and rng is not None:
                waivers.append((_norm_rel(rel), rng[0], rng[1]))
    return waivers


def _run_git(root, git_args, allow_fail=False):
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", *git_args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise _CliError(f"git failed: {exc}") from exc
    if not allow_fail and proc.returncode != 0:
        raise _CliError(proc.stderr.strip() or f"git {' '.join(git_args)} failed")
    return proc


def _loss_check(args):
    if not args.loss_check or not args.base:
        raise _CliError("--loss-check and --base REV are required")
    root = Path(args.root).resolve()
    if not root.is_dir():
        raise _CliError(f"root directory not found: {args.root}")

    waivers = []
    if args.proposal:
        try:
            waivers = _extract_waivers(json.loads(Path(args.proposal).read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise _CliError(f"failed to read proposal: {exc}") from exc

    changed = [line for line in _run_git(root, ["diff", "--name-only", args.base, "--"]).stdout.splitlines() if line]
    ls_files = [line for line in _run_git(root, ["ls-files"]).stdout.splitlines() if line]

    corpus_parts = []
    for rel_path, _cls in _doc_checks.eligible_files(root, ls_files):
        try:
            corpus_parts.append((root / rel_path).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    corpus_text = "\n\n".join(corpus_parts)

    protected, lost = [], []
    for rel_path in changed:
        cls = _doc_checks.classify(rel_path)
        if cls in ("owner_terms", "excluded"):
            protected.append(rel_path)
            continue
        if cls != "normal":
            continue
        type_proc = _run_git(root, ["cat-file", "-t", f"{args.base}:{rel_path}"], allow_fail=True)
        if type_proc.returncode != 0 or type_proc.stdout.strip() != "blob":
            continue
        old_text = _run_git(root, ["show", f"{args.base}:{rel_path}"]).stdout
        disk_path = root / rel_path
        try:
            new_text = disk_path.read_text(encoding="utf-8", errors="replace") if disk_path.is_file() else ""
        except OSError:
            new_text = ""

        new_norms = {u["norm"] for u in units(new_text, rel_path)}
        norm_path = _norm_rel(rel_path)
        for u in units(old_text, rel_path):
            if u["norm"] in new_norms:
                continue
            if any(wp == norm_path and u["start"] <= we and ws <= u["end"] for wp, ws, we in waivers):
                continue
            missing = lost_tokens(u["text"], corpus_text)
            if missing:
                lost.append({"path": rel_path, "lines": _fmt_lines(u["start"], u["end"]), "tokens": missing})

    print(json.dumps({"lost": lost, "protected": protected}))
    return 0 if not lost and not protected else 1


def _main(argv=None):
    parser = argparse.ArgumentParser(prog="doc_dupes.py")
    parser.add_argument("--loss-check", action="store_true")
    parser.add_argument("--base", default=None)
    parser.add_argument("--proposal", default=None)
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    try:
        return _loss_check(args)
    except _CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(_main())
