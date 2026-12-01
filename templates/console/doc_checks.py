"""Pure deterministic document classification, chunking, and reference checks."""
import fnmatch
import hashlib
import posixpath
from pathlib import Path, PurePosixPath
import re
import stat

__all__ = ["classify", "eligible_files", "chunk", "check_refs"]

_ELIGIBLE_SUFFIXES = frozenset({".md", ".mdx", ".rst", ".adoc"})
_SKIP_DIRS = frozenset({
    ".claude",
    "node_modules",
    "target",
    "dist",
    "build",
    "vendor",
    "graphify-out",
    "__pycache__",
})
_SECRET_PART_RE = re.compile(r"(?i)(^\.env|token|credential|\.pem$|\.key$|generated)")
_DEFAULT_EXCLUDE_GLOBS = ("docs/inbox/**", "RESUME.md")
_DEFAULT_OWNER_TERMS_GLOBS = (
    "docs/STANDING.md",
    "CLAUDE.md",
    "MEMORY.md",
    "templates/CLAUDE.section.md",
)
_MAX_FILE_BYTES = 200 * 1024
_GENERATED_HEAD_BYTES = 2 * 1024
_CP_HEADING_RE = re.compile(r"^## CP\d+", re.MULTILINE)
_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:")

_MERGE_LIMIT = 3000
_SPLIT_LIMIT = 6000
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_ATX_HEADING_RE = re.compile(r"^(#{1,6}) (.*)$")

_URL_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://|mailto:)", re.IGNORECASE)
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[/\\]")
_GLOB_CHARS = frozenset("*?[")
_INLINE_CODE_RE = re.compile(r"(`+)([^`\n]+?)\1")
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\n]+)\)")
_WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]+)\]\]")
_LINE_REF_RE = re.compile(r"^([^:\s]+):(\d+)(?:-(\d+))?$")
_CALL_SYM_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*\.)*([A-Za-z_][A-Za-z0-9_]*)\(\)$")
_FILE_SYM_RE = re.compile(r"^([^:\s]+\.[A-Za-z][A-Za-z0-9]*):([A-Za-z_][A-Za-z0-9_]*)(?:\(\))?$")
_PATH_TOKEN_RE = re.compile(r"^[A-Za-z0-9._@-]+(?:/[A-Za-z0-9._@-]+)+$")
_DOT_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,16}$")


def _norm_posix(path):
    if not path or not isinstance(path, str):
        return ""
    norm = PurePosixPath(path.replace("\\", "/")).as_posix()
    return "" if norm in ("", ".") else norm


def _match_glob(norm, pattern):
    pat = pattern.replace("\\", "/")
    if fnmatch.fnmatchcase(norm, pat):
        return True
    if pat.startswith("**/") and fnmatch.fnmatchcase(norm, pat[3:]):
        return True
    if "/**/" in pat and fnmatch.fnmatchcase(norm, pat.replace("/**/", "/")):
        return True
    if "/" not in pat and fnmatch.fnmatchcase(PurePosixPath(norm).name, pat):
        return True
    return False


def _has_skill_frontmatter(text):
    lines = text.splitlines()
    if not lines or lines[0].lstrip("\ufeff").strip() != "---":
        return False
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            end = idx
            break
    if end is None:
        return False
    keys = set()
    for line in lines[1:end]:
        match = _FRONTMATTER_KEY_RE.match(line)
        if match:
            keys.add(match.group(1))
    return "name" in keys and "description" in keys


def _has_symlink_component(root_path, norm):
    cur = root_path
    for part in PurePosixPath(norm).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _fence_states(lines):
    """Return list of bools marking lines inside (or delimiting) ``` / ~~~ fences."""
    states = []
    fence = None
    for line in lines:
        stripped = line.rstrip("\r\n")
        if fence is None:
            match = _FENCE_OPEN_RE.match(stripped)
            if match:
                marker, info = match.group(1), match.group(2)
                if marker[0] == "~" or "`" not in info:
                    fence = (marker[0], len(marker))
                    states.append(True)
                    continue
            states.append(False)
        else:
            states.append(True)
            fchar, flen = fence
            close_pat = r"^[ ]{0,3}" + re.escape(fchar) + r"{" + str(flen) + r",}[ \t]*$"
            if re.match(close_pat, stripped):
                fence = None
    return states


def _should_skip_ref(token):
    if not token or token.startswith(("/", "~", "#")):
        return True
    if _URL_RE.match(token) or _WIN_ABS_RE.match(token):
        return True
    if "<" in token or ">" in token:
        return True
    if any(ch in _GLOB_CHARS for ch in token):
        return True
    return False


def _resolve_existing(root_path, root_resolved, doc_dir, ls_set, rel, check_doc_dir=True):
    candidates = []
    if check_doc_dir and doc_dir not in ("", "."):
        candidates.append(posixpath.normpath(posixpath.join(doc_dir, rel)))
    norm_rel = posixpath.normpath(rel)
    if norm_rel not in candidates:
        candidates.append(norm_rel)
    for cand in candidates:
        if cand in ("", ".") or cand == ".." or cand.startswith("../"):
            continue
        if cand in ls_set:
            full = root_path / cand
            return full if full.exists() else cand
        full = root_path / cand
        try:
            if full.exists() and full.resolve().is_relative_to(root_resolved):
                return full
        except OSError:
            continue
    return None


def classify(path, cfg=None):
    """Classify a repo-relative doc path as excluded, owner_terms, normal, or None."""
    norm = _norm_posix(path)
    if not norm:
        return None
    posix = PurePosixPath(norm)
    if posix.suffix.lower() not in _ELIGIBLE_SUFFIXES:
        return None
    if any(part in _SKIP_DIRS for part in posix.parts):
        return None
    if any(_SECRET_PART_RE.search(part) for part in posix.parts):
        return None
    upper_name = posix.name.upper()
    if upper_name.startswith(("LICENSE", "CHANGELOG")):
        return None

    cfg = cfg or {}
    exclude_globs = (
        list(_DEFAULT_EXCLUDE_GLOBS)
        + list(cfg.get("exclude") or ())
        + list(cfg.get("append_only") or ())
    )
    if any(_match_glob(norm, pat) for pat in exclude_globs):
        return "excluded"

    owner_globs = list(_DEFAULT_OWNER_TERMS_GLOBS) + list(cfg.get("owner_terms") or ())
    if any(_match_glob(norm, pat) for pat in owner_globs):
        return "owner_terms"
    return "normal"


def eligible_files(root, ls_files, cfg=None):
    """Return [(path, cls)] for eligible non-excluded files under root."""
    root_path = Path(root)
    results = []
    for raw in ls_files:
        cls = classify(raw, cfg=cfg)
        if cls is None or cls == "excluded":
            continue
        norm = _norm_posix(raw)
        if _has_symlink_component(root_path, norm):
            continue
        full = root_path / norm
        try:
            st = full.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_FILE_BYTES:
            continue
        try:
            text = full.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if "\0" in text:
            continue
        head = text[:_GENERATED_HEAD_BYTES].lower()
        if "@generated" in head or "do not edit" in head:
            continue
        if len(_CP_HEADING_RE.findall(text)) >= 2:
            continue
        if cls == "normal" and PurePosixPath(norm).suffix.lower() == ".md":
            if _has_skill_frontmatter(text):
                cls = "owner_terms"
        results.append((raw, cls))
    return results


def _split_oversized(section):
    sec_lines = section["lines"]
    sec_fences = section["in_fence"]
    total = len(sec_lines)
    chunks = []
    pos = 0
    while pos < total:
        remaining = sum(len(line) for line in sec_lines[pos:])
        if remaining <= _SPLIT_LIMIT:
            cut = total
        else:
            acc = 0
            last_blank_out = None
            last_blank_any = None
            last_fit = None
            for idx in range(pos, total):
                acc += len(sec_lines[idx])
                if acc > _SPLIT_LIMIT:
                    break
                last_fit = idx + 1
                if sec_lines[idx].strip() == "":
                    last_blank_any = idx + 1
                    if not sec_fences[idx]:
                        last_blank_out = idx + 1
            if last_blank_out is not None and last_blank_out > pos:
                cut = last_blank_out
            elif last_blank_any is not None and last_blank_any > pos:
                cut = last_blank_any
            elif last_fit is not None and last_fit > pos:
                cut = last_fit
            else:
                cut = pos + 1
        chunks.append({
            "breadcrumb": section["breadcrumb"],
            "start": section["start"] + pos,
            "end": section["start"] + cut - 1,
            "text": "".join(sec_lines[pos:cut]),
        })
        pos = cut
    return chunks


def chunk(text, path):
    """Split markdown text into section-aware chunks with 1-based inclusive lines."""
    if not text:
        return []
    lines = text.splitlines(keepends=True)
    fences = _fence_states(lines)
    sections = []
    stack = []
    cur = None

    for idx, line in enumerate(lines):
        lineno = idx + 1
        heading = None if fences[idx] else _ATX_HEADING_RE.match(line.rstrip("\r\n"))
        if heading:
            level = len(heading.group(1))
            title = re.sub(r"\s+#+\s*$", "", heading.group(2).strip())
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            bc = " > ".join(name for _, name in stack if name)
            cur = {"breadcrumb": bc, "start": lineno, "end": lineno, "lines": [line], "in_fence": [fences[idx]], "size": len(line)}
            sections.append(cur)
        else:
            if cur is None:
                cur = {"breadcrumb": "", "start": lineno, "end": lineno, "lines": [], "in_fence": [], "size": 0}
                sections.append(cur)
            cur["end"] = lineno
            cur["lines"].append(line)
            cur["in_fence"].append(fences[idx])
            cur["size"] += len(line)

    merged = []
    for sec in sections:
        if merged and merged[-1]["size"] < _MERGE_LIMIT:
            prev = merged[-1]
            prev["end"] = sec["end"]
            prev["lines"].extend(sec["lines"])
            prev["in_fence"].extend(sec["in_fence"])
            prev["size"] += sec["size"]
            if not prev["breadcrumb"] and sec["breadcrumb"]:
                prev["breadcrumb"] = sec["breadcrumb"]
        else:
            merged.append(sec)

    output = []
    for sec in merged:
        if sec["size"] > _SPLIT_LIMIT:
            output.extend(_split_oversized(sec))
        else:
            output.append({
                "breadcrumb": sec["breadcrumb"],
                "start": sec["start"],
                "end": sec["end"],
                "text": "".join(sec["lines"]),
            })
    return output


def check_refs(root, path, text, grep, ls_files):
    """Find broken relative links, paths, line refs, symbols, and wikilinks."""
    root_path = Path(root)
    root_resolved = root_path.resolve()
    doc_dir = PurePosixPath(_norm_posix(path)).parent.as_posix()
    ls_norm = [_norm_posix(item) for item in ls_files if _norm_posix(item)]
    ls_set = set(ls_norm)
    md_files = [item for item in ls_norm if item.lower().endswith(".md")]
    md_basenames = {PurePosixPath(item).name for item in md_files}

    lines = text.splitlines(keepends=True)
    fences = _fence_states(lines)
    line_counts = {}
    findings = []
    seen = set()

    def record(kind, lineno, target, result):
        key = (kind, target)
        if key in seen:
            return
        seen.add(key)
        digest = hashlib.sha1((path + kind + target).encode("utf-8")).hexdigest()[:12]
        findings.append({
            "id": digest,
            "kind": kind,
            "path": path,
            "lines": str(lineno),
            "target": target,
            "result": result,
        })

    def file_line_count(file_path):
        key = str(file_path)
        if key not in line_counts:
            try:
                line_counts[key] = len(file_path.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                line_counts[key] = None
        return line_counts[key]

    for idx, line in enumerate(lines):
        if fences[idx]:
            continue
        lineno = idx + 1

        # Mask inline code spans when scanning markdown links and wikilinks.
        masked = _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), line)

        for match in _MD_LINK_RE.finditer(masked):
            raw_inner = match.group(1).strip()
            if _should_skip_ref(raw_inner):
                continue
            raw_target = re.split(r'\s+["\']', raw_inner, maxsplit=1)[0].strip()
            if _should_skip_ref(raw_target):
                continue
            file_part = raw_target.split("#", 1)[0].split("?", 1)[0]
            if not file_part or _should_skip_ref(file_part):
                continue
            if _resolve_existing(root_path, root_resolved, doc_dir, ls_set, file_part, check_doc_dir=True) is None:
                record("link", lineno, file_part, "missing")

        for match in _WIKILINK_RE.finditer(masked):
            raw_wiki = match.group(1).strip()
            if _should_skip_ref(raw_wiki):
                continue
            target = raw_wiki.split("|", 1)[0].split("#", 1)[0].strip()
            if not target or _should_skip_ref(target):
                continue
            wanted = target if target.lower().endswith(".md") else target + ".md"
            if "/" in wanted:
                found = any(item == wanted or item.endswith("/" + wanted) for item in md_files)
            else:
                found = wanted in md_basenames
            if not found:
                record("wikilink", lineno, target, "missing")

        for match in _INLINE_CODE_RE.finditer(line):
            tok = match.group(2).strip()
            if not tok or any(ch.isspace() for ch in tok) or _should_skip_ref(tok):
                continue

            line_match = _LINE_REF_RE.match(tok)
            if line_match:
                file_part = line_match.group(1)
                start_n = int(line_match.group(2))
                end_m = int(line_match.group(3)) if line_match.group(3) else None
                if start_n >= 1 and not _should_skip_ref(file_part):
                    found = _resolve_existing(root_path, root_resolved, doc_dir, ls_set, file_part, check_doc_dir=True)
                    if isinstance(found, Path) and found.is_file():
                        count = file_line_count(found)
                        if count is not None and (count < start_n or (end_m is not None and count < end_m)):
                            record("line", lineno, tok, "past_eof")
                continue

            call_match = _CALL_SYM_RE.match(tok)
            if call_match:
                if not grep(call_match.group(1)):
                    record("symbol", lineno, tok, "no_hit")
                continue

            file_sym_match = _FILE_SYM_RE.match(tok)
            if file_sym_match:
                if not grep(file_sym_match.group(2)):
                    record("symbol", lineno, tok, "no_hit")
                continue

            if "/" in tok and _PATH_TOKEN_RE.match(tok):
                suffix = PurePosixPath(tok).suffix
                if _DOT_SUFFIX_RE.match(suffix):
                    if _resolve_existing(root_path, root_resolved, doc_dir, ls_set, tok, check_doc_dir=False) is None:
                        record("path", lineno, tok, "missing")

    return findings
