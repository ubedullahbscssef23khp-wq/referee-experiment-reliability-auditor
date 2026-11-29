"""Deterministic repository checks for Flagsmith experiment instrumentation.

Scope: JavaScript/TypeScript (client + Node) and shell setup scripts. The JS API names
(identify, getExperimentFlag, useExperiment, trackEvent, flushEvents, Node close) come from
Flagsmith's "Run an Experiment" docs. Python SDK call names are not checked: only the
package version is, and everything else is reported UNKNOWN rather than guessed.
"""
from __future__ import annotations

import json
import os
import re
import stat
from bisect import bisect_left, bisect_right
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from .models import Finding, ScanReport, Severity, Status

# Directory names never descended into, at any depth: VCS metadata, dependency/vendor trees, build output,
# caches, virtualenvs, REFEREE's own backups and the `_restore` recovery copy. Ordinary source names are not here.
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".referee", "__pycache__", "dist", "build", ".venv", "venv",
             "_restore", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox"}
JS_EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
SHELL_EXT = {".sh", ".bash", ".yml", ".yaml"}
MAX_BYTES = 1_000_000

MIN_VERSIONS = {  # from the "Set up with a coding agent" docs
    "@flagsmith/flagsmith": (12, 4, 0),
    "@flagsmith/nodejs": (9, 1, 0),
}
PY_MIN = ("flagsmith", (6, 3, 0))

RANDOM_RE = re.compile(r"Math\.random|randomUUID|\buuid\w*\s*\(|\bv4\s*\(|nanoid|shortid|\bcuid|\bulid|faker|"
                       r"Date\.now|new Date\(\)|randomBytes|\.random\w*\s*\(")
LOCK_NAMES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml"}
MAX_LOCK_BYTES = 30_000_000
FLUSH_RE = re.compile(r"\bflushEvents\s*\(|\b\w*[fF]lagsmith\w*\.close\s*\(")
IDENTIFY_RE = re.compile(r"\bidentify\s*\(")


MAX_EVIDENCE_CHARS = 240  # evidence excerpt per finding; line numbers stay exact (Phase 1.4.3)
_NON_SPACE = re.compile(r"\S")


@dataclass
class Source:
    rel: str
    text: str
    lines: list[str] = field(default_factory=list)
    # built lazily, once per file (Phase 1.4.2 corrective patch: line numbers used to be counted from the start of
    # the file for every call, which made files with many calls quadratic)
    _newlines: Optional[list[int]] = field(default=None, init=False, repr=False, compare=False)
    _decls: Optional[dict[str, tuple[list[int], list[str]]]] = field(default=None, init=False, repr=False,
                                                                     compare=False)
    # set when a find_calls pass ran out of its argument-scanning budget: some calls were not analysed
    incomplete: bool = field(default=False, init=False, repr=False, compare=False)
    _lex: Optional["LexMap"] = field(default=None, init=False, repr=False, compare=False)

    @property
    def lex(self) -> "LexMap":
        """Lexical map of this file (JavaScript/TypeScript rules only), built once."""
        if self._lex is None:
            self._lex = lex_js(self.text)
        return self._lex

    def in_code(self, offset: int) -> bool:
        """False inside a comment, string, template text or regex literal. AMBIGUOUS spans count as code (as before
        this patch) and scan() reports the file UNKNOWN."""
        return self.lex.kind(offset) in (CODE, AMBIGUOUS)

    def __post_init__(self) -> None:
        # Split on "\n" only (Phase 1.5, P15-05): exactly the numbering of line_of() and of patches.py.
        # str.splitlines() also breaks on \x0b, \x0c, \x1c-\x1e, \x85, U+2028/U+2029, so after such a character a
        # rule's line number pointed at a different line than the patch editor used (wrong-line edits).
        # read_inside() has already normalised \r\n and lone \r to \n, so no \r remains here.
        self.lines = self.text.split("\n")

    def line_of(self, offset: int) -> int:
        """1 + the number of '\\n' before `offset` (unchanged definition, so CRLF and LF files number identically).
        O(n) once per file to index the newlines, then O(log n) per call."""
        if self._newlines is None:
            nl, find = [], self.text.find
            i = find("\n")
            while i != -1:
                nl.append(i)
                i = find("\n", i + 1)
            self._newlines = nl
        return bisect_left(self._newlines, offset) + 1

    def snippet(self, line: int) -> str:
        """The evidence line, stripped. A line longer than MAX_EVIDENCE_CHARS (minified code) is cut to a bounded,
        explicitly marked excerpt (Phase 1.4.3): every finding used to copy the whole line, so a single-line file with
        many findings needed memory proportional to findings x file size. Only bounded slices are made here."""
        if not 0 < line <= len(self.lines):
            return ""
        text = self.lines[line - 1]
        m = _NON_SPACE.search(text)
        if m is None:
            return ""
        start = m.start()
        if len(text) - start <= MAX_EVIDENCE_CHARS:
            return text[start:].rstrip()
        return (f"{text[start:start + MAX_EVIDENCE_CHARS]}... [{len(text) - start - MAX_EVIDENCE_CHARS} more "
                "characters on this line]")


@dataclass
class Call:
    name: str
    line: int
    args: list[str]


@dataclass
class Context:
    root: Path
    sources: list[Source]
    metric_events: list[str]
    deps: dict[str, tuple[str, str]]  # package -> (version spec, manifest rel path)
    pkgs: dict[str, dict] = field(default_factory=dict)  # package.json rel path -> parsed json
    locks: dict[str, str] = field(default_factory=dict)  # lockfile rel path -> raw text
    installed: dict[str, str] = field(default_factory=dict)  # "<dir>|<pkg>" -> version from node_modules

    @property
    def js(self) -> list[Source]:
        return [s for s in self.sources if Path(s.rel).suffix in JS_EXT]

    @property
    def shell(self) -> list[Source]:
        return [s for s in self.sources if Path(s.rel).suffix in SHELL_EXT or Path(s.rel).name == "Makefile"]


# ---------- parsing helpers ----------

# ---------- bounded JavaScript lexical map (final correctness patch) ----------
# Not a JavaScript parser. One linear pass records which spans are comments, string literals, template-literal text
# and regex literals, so text inside them never counts as code (a commented-out `trackEvent(...)` or a string such
# as "flag.value === 'x'" used to produce PASS findings). Template `${...}` bodies are code. Where the lexer cannot
# be sure it is still in sync -- a '/" string reaching a newline, an unterminated comment, template or regex
# literal -- everything from that point to the end of the file is AMBIGUOUS, and scan() reports the file UNKNOWN.
# Known approximation: regex-vs-division after `)`, `]` or `}` is decided as division.
CODE, COMMENT, STRING, TEMPLATE, REGEX, AMBIGUOUS = "code", "comment", "string", "template", "regex", "ambiguous"
_STOP_TOP = re.compile(r"[/'\"`]")         # outside any `${...}`: braces do not matter
_STOP_NESTED = re.compile(r"[/'\"`{}]")    # inside `${...}`: braces decide where the substitution ends
_TPL_STOP = re.compile(r"[`\\$]")
_STR_STOP = {q: re.compile(r"[\\\n" + q + r"]") for q in "'\""}
_REGEX_PREV = frozenset("(,=:[!&|?{};+-*%<>~^")
_REGEX_WORDS = frozenset({"return", "typeof", "case", "do", "else", "in", "of", "new", "delete", "void", "throw",
                          "instanceof", "yield", "await"})


@dataclass
class LexMap:
    """Sorted, non-overlapping non-code spans [start, end) with their kind; everything else is CODE."""
    starts: list[int]
    ends: list[int]
    kinds: list[str]

    def region(self, pos: int) -> Optional[tuple[int, int, str]]:
        k = bisect_right(self.starts, pos) - 1
        if k >= 0 and pos < self.ends[k]:
            return self.starts[k], self.ends[k], self.kinds[k]
        return None

    def kind(self, pos: int) -> str:
        r = self.region(pos)
        return r[2] if r else CODE

    @property
    def ambiguous(self) -> bool:
        return bool(self.kinds) and self.kinds[-1] == AMBIGUOUS


def _regex_allowed(text: str, last_sig: int) -> bool:
    """Can a `/` after the significant character at last_sig start a regex literal (rather than divide)?"""
    if last_sig < 0:
        return True
    c = text[last_sig]
    if c in _REGEX_PREV:
        return True
    if c.isalnum() or c in "_$":
        k = last_sig
        while k >= 0 and last_sig - k < 16 and (text[k].isalnum() or text[k] in "_$"):
            k -= 1
        return text[k + 1:last_sig + 1] in _REGEX_WORDS
    return False


def _regex_end(text: str, k: int) -> int:
    """`/` at k starts a regex literal: index after its flags, or -1 if a newline or EOF comes first."""
    i, n, in_class = k + 1, len(text), False
    while i < n:
        c = text[i]
        if c == "\n":
            return -1
        if c == "\\":
            i += 2
            continue
        if in_class:
            in_class = c != "]"
        elif c == "[":
            in_class = True
        elif c == "/":
            i += 1
            while i < n and (text[i].isalnum() or text[i] in "_$"):
                i += 1
            return i
        i += 1
    return -1


def _quoted_end(text: str, k: int) -> int:
    """'/" at k opens a string: index after its closing quote, or -1 if an unescaped newline or EOF comes first."""
    stop, i = _STR_STOP[text[k]], k + 1
    while True:
        m = stop.search(text, i)
        if not m or m.group() == "\n":
            return -1
        if m.group() == "\\":
            i = m.start() + 2  # escaped character, including a line continuation
            continue
        return m.start() + 1


def lex_js(text: str) -> LexMap:
    starts: list[int] = []
    ends: list[int] = []
    kinds: list[str] = []
    n, i, last_sig = len(text), 0, -1
    subs: list[tuple[int, int]] = []  # open `${`: (brace depth, offset of the `${`)
    tpl_start = -1                      # >= 0 while inside template-literal text

    def add(s: int, e: int, kind: str) -> None:
        starts.append(s)
        ends.append(e)
        kinds.append(kind)

    def ambiguous_from(pos: int) -> LexMap:
        while starts and starts[-1] >= pos:
            starts.pop(), ends.pop(), kinds.pop()
        if ends and ends[-1] > pos:
            ends[-1] = pos
        add(pos, n, AMBIGUOUS)
        return LexMap(starts, ends, kinds)

    while i < n:
        if tpl_start >= 0:  # template-literal text
            m = _TPL_STOP.search(text, i)
            if not m:
                return ambiguous_from(tpl_start)
            k, c = m.start(), m.group()
            if c == "\\":
                i = k + 2
            elif c == "$":
                if text.startswith("${", k):
                    add(tpl_start, k + 2, TEMPLATE)
                    subs.append((0, k))
                    tpl_start, i, last_sig = -1, k + 2, k + 1
                else:
                    i = k + 1
            else:  # closing backtick
                add(tpl_start, k + 1, TEMPLATE)
                tpl_start, i, last_sig = -1, k + 1, k
            continue
        m = (_STOP_NESTED if subs else _STOP_TOP).search(text, i)
        if not m:
            break
        k = m.start()
        j = k
        while j > i and text[j - 1].isspace():
            j -= 1
        if j > i:
            last_sig = j - 1
        c = text[k]
        if c in "'\"":
            e = _quoted_end(text, k)
            if e == -1:
                return ambiguous_from(k)
            add(k, e, STRING)
            i, last_sig = e, e - 1
        elif c == "`":
            tpl_start, i = k, k + 1
        elif c == "{":
            subs[-1] = (subs[-1][0] + 1, subs[-1][1])
            i, last_sig = k + 1, k
        elif c == "}":
            depth, pos = subs[-1]
            if depth == 0:  # end of `${...}`: back to template text
                subs.pop()
                tpl_start, i = k, k + 1
            else:
                subs[-1] = (depth - 1, pos)
                i, last_sig = k + 1, k
        elif text.startswith("//", k):
            e = text.find("\n", k)
            e = n if e == -1 else e
            add(k, e, COMMENT)
            i = e
        elif text.startswith("/*", k):
            e = text.find("*/", k + 2)
            if e == -1:
                return ambiguous_from(k)
            add(k, e + 2, COMMENT)
            i = e + 2
        elif _regex_allowed(text, last_sig):
            e = _regex_end(text, k)
            if e == -1:
                return ambiguous_from(k)
            add(k, e, REGEX)
            i, last_sig = e, e - 1
        else:  # division
            i, last_sig = k + 1, k
    if tpl_start >= 0:
        return ambiguous_from(tpl_start)
    if subs:
        return ambiguous_from(subs[0][1])
    return LexMap(starts, ends, kinds)


# Characters with no effect on split_args' state, skipped at C speed (Phase 1.4.2 corrective patch). Outside a string
# only quotes, brackets and commas matter (a backslash is ordinary there); inside one, only a backslash and the quote.
_CODE_RUN = re.compile(r"[^'\"`()\[\]{},]+")
_STR_RUN = {q: re.compile(r"[^\\" + q + r"]+") for q in "'\"`"}
# Per find_calls pass, at most len(text) + this many characters are scanned for arguments. Normal code needs about
# len(text); many unclosed calls (each argument scan running to the end of the file) used to make this quadratic.
CALL_SCAN_SLACK = 65_536


def split_args(text: str, start: int, limit: Optional[int] = None) -> tuple[list[str], int]:
    """Parse call arguments beginning just after '('. Returns (args, index after ')'), or (args, stop index) if no
    closing bracket is found before the end of the text or `limit` (exclusive)."""
    end = len(text) if limit is None else min(len(text), limit)
    args, depth, cur, i, quote = [], 0, [], start, None
    while i < end:
        if quote:
            m = _STR_RUN[quote].match(text, i, end)
            if m:
                cur.append(m.group())
                i = m.end()
                continue
            ch = text[i]
            cur.append(ch)
            if ch == "\\" and i + 1 < len(text):
                cur.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = None
            i += 1
            continue
        m = _CODE_RUN.match(text, i, end)
        if m:
            cur.append(m.group())
            i = m.end()
            continue
        ch = text[i]
        if ch in "'\"`":
            quote = ch
            cur.append(ch)
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            if depth == 0:
                tail = "".join(cur).strip()
                if tail or args:
                    args.append(tail)
                return args, i + 1
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    return args, i


def find_calls(src: Source, names: str) -> list[Call]:
    """Calls to `names` with their arguments. Argument scanning shares one budget per pass; a call that would exceed
    it is not analysed and the file is marked incomplete (reported as an RF000 UNKNOWN by scan())."""
    pattern = re.compile(rf"\b(?P<n>{names})\s*\(")
    text, out = src.text, []
    budget = len(text) + CALL_SCAN_SLACK
    for m in pattern.finditer(text):
        if not src.in_code(m.start()):  # commented out, or text inside a string/template/regex literal
            continue
        limit = m.end() + budget
        args, stop = split_args(text, m.end(), limit)
        if stop >= limit and limit < len(text):  # budget exhausted before the call closed or the file ended
            src.incomplete = True
            break
        budget -= stop - m.end()
        out.append(Call(m.group("n"), src.line_of(m.start()), args))
    return out


# One complete string token (RF003 review G2): the body may not contain its own unescaped quote, so an expression
# such as 'a' + 'b' is not mistaken for the single literal "a' + 'b". Template literals may not contain ${...}.
_LIT_SQ = re.compile(r"'((?:[^'\\\n]|\\.)*)'", re.S)
_LIT_DQ = re.compile(r'"((?:[^"\\\n]|\\.)*)"', re.S)
_LIT_TPL = re.compile(r"`((?:[^`\\$]|\\.|\$(?!\{))*)`", re.S)
_SIMPLE_ESCAPE = re.compile(r"\\(['\"`\\])")
_ONLY_SIMPLE_ESCAPES = re.compile(r"(?:[^\\]|\\['\"`\\])*", re.S)


def literal(arg: str) -> Optional[str]:
    """The value of `arg` if it is exactly one string literal, else None. Only quote and backslash escapes are
    decoded; any other escape sequence (\\n, \\u..., \\x...) is not interpreted and gives None (unknown)."""
    s = arg.strip()
    for rx in (_LIT_SQ, _LIT_DQ, _LIT_TPL):
        m = rx.fullmatch(s)
        if m:
            body = m.group(1)
            if "\\" not in body:
                return body
            if not _ONLY_SIMPLE_ESCAPES.fullmatch(body):  # escapes are read in pairs, so \\n is "\" + "n"
                return None
            return _SIMPLE_ESCAPE.sub(r"\1", body)
    return None


def parse_ver(spec: str) -> Optional[tuple[int, int, int]]:
    m = re.search(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", spec)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_") or "variant"


def logical_lines(src: Source) -> Iterator[tuple[int, str]]:
    """Yield (first physical line number, joined text) honouring trailing-backslash continuations. Full-line `#`
    comments (shell, YAML, Makefile) are skipped; a comment line does not continue onto the next one. A `#` later in
    a line, and commands quoted inside strings (e.g. echo "flagsmith ..."), are not recognised."""
    i = 0
    while i < len(src.lines):
        if src.lines[i].lstrip().startswith("#"):
            i += 1
            continue
        start, parts = i + 1, [src.lines[i]]
        while parts[-1].rstrip().endswith("\\") and i + 1 < len(src.lines):
            i += 1
            parts.append(src.lines[i])
        joined = " ".join(p.rstrip().rstrip("\\") for p in parts)
        yield start, joined
        i += 1


# Phase 1.6 (Batch E): within one scan, at most this many findings are materialised per (rule, file, title, status).
# Further ones return one shared placeholder (no new object), and scan() replaces the placeholders with a single
# summary finding of the SAME status carrying the exact count, so the verdict is unchanged and nothing is silently
# dropped. Hostile input used to create ~57k findings (127 MB peak, 33 MB JSON) for a 960 KB file.
MAX_SIMILAR_FINDINGS = 200
_JSX_CLOSING_TAG = re.compile(r"</(?:[A-Za-z_$][\w$.:\-]{0,64})?\s{0,16}>")
_LIMITS: ContextVar[Optional[dict]] = ContextVar("referee_finding_limits", default=None)


def f(rule: str, title: str, status: Status, sev: Severity, explanation: str, remediation: str,
      src: Optional[Source] = None, line: Optional[int] = None, fixable: bool = False,
      meta: Optional[dict[str, str]] = None, file: Optional[str] = None, heuristic: bool = False) -> Finding:
    limits = _LIMITS.get()
    if limits is not None:
        key = (rule, src.rel if src else file, title, status)
        n = limits["counts"][key] = limits["counts"].get(key, 0) + 1
        if n > MAX_SIMILAR_FINDINGS:
            if key not in limits["placeholders"]:
                limits["placeholders"][key] = Finding(rule_id=rule, title=title, status=status, severity=sev,
                                                      explanation=explanation, remediation=remediation, file=key[1],
                                                      heuristic=heuristic)
            return limits["placeholders"][key]
    return Finding(rule_id=rule, title=title, status=status, severity=sev, explanation=explanation,
                   remediation=remediation, file=(src.rel if src else file), line=line,
                   evidence=(src.snippet(line) if src and line else None), fixable=fixable,
                   meta=meta or {}, heuristic=heuristic)


def _summarise_overflow(findings: list[Finding], limits: dict) -> list[Finding]:
    """Drop the placeholders and add one summary per over-limit group, in first-occurrence order."""
    keys_by_id = {id(p): k for k, p in limits["placeholders"].items()}
    emitted: set = set()
    out: list[Finding] = []
    for x in findings:
        key = keys_by_id.get(id(x))
        if key is None:          # an ordinary finding
            out.append(x)
        elif key not in emitted:  # first placeholder of an over-limit group: its summary takes this position
            emitted.add(key)
            p, extra = limits["placeholders"][key], limits["counts"][key] - MAX_SIMILAR_FINDINGS
            out.append(Finding(
                rule_id=p.rule_id, title=f"{p.title} ({extra} more not listed)", status=p.status, severity=p.severity,
                explanation=(f"{extra} further findings of this kind in {p.file or 'the repository'} were not listed "
                             f"individually (limit {MAX_SIMILAR_FINDINGS} per rule, file, title and status). They have "
                             "this same status, so the verdict is unchanged; they are not offered as automatic fixes."),
                remediation=p.remediation, file=p.file, heuristic=p.heuristic))
    return out


# ---------- safe traversal ----------

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_NAME_SURROGATE = 0x20000000  # reparse tags that redirect to another path (symlinks, junctions/mount points)


def normalize_excludes(excludes: Optional[Iterable[str]]) -> list[str]:
    """Validate --exclude values: paths relative to the scan root, POSIX or Windows separators.
    An exclusion matches that exact path and everything below it, on whole path components only."""
    out: list[str] = []
    for raw in excludes or ():
        e = str(raw).replace("\\", "/").strip()
        while e.startswith("./"):
            e = e[2:]
        e = e.rstrip("/")
        if e.startswith("/") or re.match(r"^[A-Za-z]:", e) or e.startswith("~"):
            raise ValueError(f"--exclude must be relative to the scan root: {raw!r}")
        parts = [p for p in e.split("/") if p not in ("", ".")]
        if not parts:
            raise ValueError(f"--exclude {raw!r} would exclude the entire scan root")
        if ".." in parts:
            raise ValueError(f"--exclude must not contain '..': {raw!r}")
        out.append("/".join(parts))
    return sorted(set(out))


# Windows file systems are case-insensitive: `Node_Modules`, `_RESTORE` or `--exclude SRC/GEN` must match there.
_fold = str.lower if os.name == "nt" else (lambda s: s)
_SKIP_FOLDED = {_fold(d) for d in SKIP_DIRS}


def _excluded(rel: str, excludes: list[str]) -> bool:
    r = _fold(rel)
    return any(r == _fold(e) or r.startswith(_fold(e) + "/") for e in excludes)


def _relevant(name: str) -> bool:
    """File names the scanner would read; unread files of any other type do not affect the audit."""
    return (Path(name).suffix in JS_EXT | SHELL_EXT or name in {"Makefile", "package.json"} or name in LOCK_NAMES
            or name.startswith("requirements"))


def _is_redirect(entry: os.DirEntry, st: os.stat_result) -> bool:
    """True for symlinks, Windows junctions and any other name-surrogate reparse point."""
    if entry.is_symlink() or stat.S_ISLNK(st.st_mode):
        return True
    is_junction = getattr(entry, "is_junction", None)
    if is_junction is not None and is_junction():
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _REPARSE_POINT) and bool(getattr(st, "st_reparse_tag", 0) & _NAME_SURROGATE)


def _inside(root_real: str, path: str) -> bool:
    real = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(root_real)
    return real == base or real.startswith(base.rstrip(os.sep) + os.sep)


Skipped = list[tuple[str, str]]  # (posix rel path, reason) for paths the scanner did not read


def walk_files(root: Path, excludes: list[str], skipped: Skipped) -> list[tuple[str, Path, int]]:
    """Deterministic (sorted) list of (posix rel path, path, size) for regular files under root.
    Never descends into SKIP_DIRS, excluded paths, symlinks, junctions or other redirections.
    Unreadable directories and redirected directories/relevant files are recorded in `skipped`."""
    found: list[tuple[str, Path, int]] = []
    stack: list[tuple[str, str]] = [(str(root), "")]
    while stack:
        directory, drel = stack.pop()
        try:
            with os.scandir(directory) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            skipped.append((drel or ".", f"unreadable directory ({exc.strerror or exc})"))
            continue
        for e in entries:
            rel = f"{drel}/{e.name}" if drel else e.name
            if _excluded(rel, excludes):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError as exc:
                skipped.append((rel, f"cannot stat ({exc.strerror or exc})"))
                continue
            if _fold(e.name) in _SKIP_FOLDED:
                # never scanned whatever it is (real directory, junction or symlink): node_modules, .venv, ...
                if stat.S_ISDIR(st.st_mode) or _is_redirect(e, st):
                    continue
            if _is_redirect(e, st):
                if e.is_dir() or _relevant(e.name):  # a redirected directory may hold anything
                    skipped.append((rel, "symlink/junction not followed"))
                continue
            if stat.S_ISDIR(st.st_mode):
                if _fold(e.name) not in _SKIP_FOLDED:
                    stack.append((e.path, rel))
            elif stat.S_ISREG(st.st_mode):
                found.append((rel, Path(e.path), st.st_size))
    found.sort(key=lambda t: t[0])
    return found


def read_inside(root_real: str, path: Path, max_bytes: int) -> tuple[Optional[str], str]:
    """Read a UTF-8 text file only if it is a regular, non-redirected file inside the root.
    Returns (text, "") or (None, reason). The opened handle is compared with the lstat result to
    narrow the window between check and use."""
    try:
        lst = os.lstat(path)
        if not stat.S_ISREG(lst.st_mode) or _is_reparse_redirect_stat(lst):
            return None, "not a regular file"
        if lst.st_nlink > 1:
            # A hard link is the same file as another directory entry that may be outside the repository; its
            # content (and evidence snippets of it) cannot be attributed to the repository. Fail closed (RF000).
            return None, "hard-linked file (its content may also live outside the repository)"
        if lst.st_size > max_bytes:
            return None, "too large"
        if not _inside(root_real, str(path)):
            return None, "resolves outside the scan root"
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as fh:
            fst = os.fstat(fh.fileno())
            if (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino) or not stat.S_ISREG(fst.st_mode):
                return None, "file changed during scan"
            if fst.st_nlink > 1:
                return None, "hard-linked file (its content may also live outside the repository)"
            data = fh.read(max_bytes + 1)
    except OSError as exc:
        return None, f"unreadable ({exc.strerror or exc})"
    if len(data) > max_bytes:
        return None, "too large"
    try:
        text = data.decode("utf-8-sig")  # a leading BOM (npm and many editors accept it) is not content
    except UnicodeDecodeError:
        return None, "not valid UTF-8"
    return text.replace("\r\n", "\n").replace("\r", "\n"), ""  # same newline handling as read_text()


def _is_reparse_redirect_stat(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or (bool(attrs & _REPARSE_POINT)
                                        and bool(getattr(st, "st_reparse_tag", 0) & _NAME_SURROGATE))


# ---------- context building ----------

def build_context(root: Path, metric_events: list[str], exclude: Optional[Iterable[str]] = None,
                  skipped: Optional[Skipped] = None) -> Context:
    root = root.resolve()
    root_real = os.path.realpath(root)
    excludes = normalize_excludes(exclude)
    skipped = skipped if skipped is not None else []
    sources: list[Source] = []
    deps: dict[str, tuple[str, str]] = {}
    pkgs: dict[str, dict] = {}
    locks: dict[str, str] = {}
    for rel, p, size in walk_files(root, excludes, skipped):
        if p.name in LOCK_NAMES:
            text, why = read_inside(root_real, p, MAX_LOCK_BYTES)
            if text is None:
                skipped.append((rel, why))
            else:
                locks[rel] = text
            continue
        if not _relevant(p.name):
            continue
        text, why = read_inside(root_real, p, MAX_BYTES)
        if text is None:
            skipped.append((rel, why))
            continue
        if p.name == "package.json":
            try:
                data = json.loads(text)
            except (ValueError, RecursionError):  # JSONDecodeError, int-digit limit, nesting too deep (Phase 1.4.3)
                skipped.append((rel, "invalid JSON"))
                continue
            if not isinstance(data, dict):
                skipped.append((rel, "not a JSON object"))
                continue
            pkgs[rel] = data
            for key in ("dependencies", "devDependencies", "peerDependencies"):
                for name, spec in (data.get(key) or {}).items():
                    deps[name] = (str(spec), rel)
        elif p.name.startswith("requirements"):
            for ln in text.splitlines():
                m = re.match(r"\s*(flagsmith)\s*([<>=~!]=?\s*[\d.]+)?", ln, re.I)
                if m:
                    deps["py:flagsmith"] = (m.group(2) or "", rel)
        else:
            sources.append(Source(rel, text))
    ctx = Context(root, sources, metric_events, deps, pkgs, locks)
    for pkg_rel in pkgs:  # installed versions straight from node_modules, if present
        d = Path(pkg_rel).parent
        for name in list(MIN_VERSIONS) + ["flagsmith-nodejs"]:
            mp_rel = (d / "node_modules" / name / "package.json").as_posix()
            if _excluded(mp_rel, excludes):  # an explicit --exclude also covers this direct lookup
                continue
            mp = root / d / "node_modules" / name / "package.json"
            if mp.is_file() and not mp.is_symlink():
                # node_modules may legitimately use links (pnpm), but never to files outside the scan root
                text, _why = read_inside(root_real, mp, MAX_BYTES)
                if text is None:
                    continue
                try:
                    ctx.installed[f"{d.as_posix()}|{name}"] = str(json.loads(text)["version"])
                except (ValueError, RecursionError, KeyError, TypeError):  # hostile JSON never escapes (Phase 1.4.3)
                    pass
    return ctx


def _min_version(versions: list[str]) -> Optional[str]:
    parsed = [(parse_ver(v), v) for v in versions if parse_ver(v)]
    return min(parsed)[1] if parsed else None


def locked_version(ctx: Context, pkg: str, manifest_rel: str) -> tuple[Optional[str], str]:
    """Best installed/locked version for pkg next to its manifest. Returns (version, source)."""
    d = Path(manifest_rel).parent
    inst = ctx.installed.get(f"{d.as_posix()}|{pkg}")
    if inst:
        return inst, f"node_modules/{pkg}/package.json"
    for name in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml"):
        rel = (d / name).as_posix() if d.as_posix() != "." else name
        text = ctx.locks.get(rel)
        if text is None:
            continue
        found: list[str] = []
        if name == "package-lock.json":
            try:
                data = json.loads(text)
                v = ((data.get("packages") or {}).get(f"node_modules/{pkg}") or {}).get("version") \
                    or ((data.get("dependencies") or {}).get(pkg) or {}).get("version")
                if v:
                    found.append(str(v))
            except (ValueError, RecursionError, AttributeError, TypeError):  # unusable lockfile: no locked version
                pass
        elif name == "yarn.lock":
            lines = text.splitlines()
            for i, ln in enumerate(lines):
                if re.match(rf"""^["']?{re.escape(pkg)}@""", ln) and ln.rstrip().endswith(":"):
                    for nxt in lines[i + 1:i + 6]:
                        m = re.match(r"""\s+version:?\s+["']?([^"'\s]+)""", nxt)
                        if m:
                            found.append(m.group(1))
                            break
        else:
            q = re.escape(pkg)
            found += re.findall(rf"""['"]?{q}['"]?:\s*\n\s+specifier:[^\n]*\n\s+version:\s*['"]?(\d+\.\d+\.\d+)""", text)
            found += re.findall(rf"""['"/]?{q}[@/](\d+\.\d+\.\d+)""", text)
        v = _min_version(found)  # most conservative if several resolved versions exist
        if v:
            return v, rel
    return None, ""


# ---------- rules ----------

def _is_exact(spec: str) -> bool:
    return bool(re.fullmatch(r"=?\s*v?\d+\.\d+\.\d+", spec.strip()))


def rf001_sdk_version(ctx: Context) -> list[Finding]:
    """Installed/locked version wins over the declared range; a range alone is never called compatible."""
    out: list[Finding] = []
    found = False
    for name, minimum in MIN_VERSIONS.items():
        if name not in ctx.deps:
            continue
        found = True
        spec, manifest = ctx.deps[name]
        need = ".".join(map(str, minimum))
        declared = parse_ver(spec)
        locked, lock_src = locked_version(ctx, name, manifest)
        title = f"{name} version"
        if locked and parse_ver(locked):
            if parse_ver(locked) < minimum:
                out.append(f("RF001", title, Status.FAIL, Severity.HIGH,
                             f"Locked/installed {name} {locked} (from {lock_src}) predates experimentation support ({need}+); it cannot send events.",
                             f"Upgrade: npm install {name}@^{need} and commit the lockfile.", file=manifest))
            else:
                note = "" if (declared and declared >= minimum) else f" The declared range '{spec}' still permits older versions."
                out.append(f("RF001", title, Status.PASS, Severity.INFO,
                             f"Locked/installed version {locked} (from {lock_src}) satisfies {need}+.{note}", "None", file=manifest))
        elif declared is None:
            out.append(f("RF001", title, Status.UNKNOWN, Severity.MEDIUM,
                         f"Declared version '{spec}' could not be parsed and no lockfile entry was found.",
                         f"Make sure {name} {need}+ is installed.", file=manifest))
        elif declared < minimum and _is_exact(spec):
            out.append(f("RF001", title, Status.FAIL, Severity.HIGH,
                         f"{name} is pinned to {spec}, below the documented minimum {need}.",
                         f"Upgrade: npm install {name}@^{need}", file=manifest))
        elif declared < minimum:
            out.append(f("RF001", title, Status.WARNING, Severity.MEDIUM,
                         f"Declared range '{spec}' permits versions below {need} and no lockfile entry was found, so the installed version is unverified.",
                         f"Raise the range to ^{need} and commit a lockfile.", file=manifest))
        else:
            out.append(f("RF001", title, Status.WARNING, Severity.LOW,
                         f"Declared range '{spec}' satisfies {need}+, but no lockfile/node_modules entry was found; installed version is unverified.",
                         "Commit package-lock.json / yarn.lock / pnpm-lock.yaml.", file=manifest))
    if "flagsmith-nodejs" in ctx.deps:
        found = True
        out.append(f("RF001", "Legacy Node SDK", Status.FAIL, Severity.HIGH,
                     "The older flagsmith-nodejs package cannot send experiment events (per Flagsmith docs).",
                     "Switch to @flagsmith/nodejs 9.1.0+.", file=ctx.deps["flagsmith-nodejs"][1]))
    if "flagsmith" in ctx.deps:
        found = True
        out.append(f("RF001", "npm package 'flagsmith'", Status.WARNING, Severity.MEDIUM,
                     "Docs list @flagsmith/flagsmith 12.4.0+ for JavaScript; the unscoped 'flagsmith' package is not listed.",
                     "Verify you are not on a legacy client; use @flagsmith/flagsmith.", file=ctx.deps["flagsmith"][1]))
    if "py:flagsmith" in ctx.deps:
        found = True
        spec, manifest = ctx.deps["py:flagsmith"]
        ver = parse_ver(spec)
        need = ".".join(map(str, PY_MIN[1]))
        if ver is None:
            out.append(f("RF001", "Python flagsmith version", Status.UNKNOWN, Severity.MEDIUM,
                         f"No pinned version found. Experiments need flagsmith {need}+. Python lockfiles/environments are not inspected; call patterns are not scanned.",
                         f"Pin flagsmith>={need}.", file=manifest))
        elif ver < PY_MIN[1]:
            out.append(f("RF001", "Python flagsmith version", Status.FAIL, Severity.HIGH,
                         f"flagsmith {spec} is older than {need}.", f"Upgrade to flagsmith>={need}.", file=manifest))
        elif _is_exact(spec.lstrip("=").strip()) and "==" in spec:
            out.append(f("RF001", "Python flagsmith version", Status.PASS, Severity.INFO,
                         f"Pinned {spec} satisfies {need}+. Python environments/lockfiles are not inspected and call patterns are not scanned.",
                         "None", file=manifest))
        else:
            out.append(f("RF001", "Python flagsmith version", Status.WARNING, Severity.LOW,
                         f"Range '{spec}' satisfies {need}+ but the installed version is unverified (Python lockfiles are not inspected).",
                         "Pin the version or verify with pip.", file=manifest))
    if not found:
        out.append(f("RF001", "Flagsmith SDK detected", Status.UNKNOWN, Severity.MEDIUM,
                     "No supported Flagsmith SDK dependency found in package.json or requirements*.txt (other ecosystems are not supported).",
                     "Run REFEREE from the application's repository root."))
    return out


def rf002_variation_keys(ctx: Context) -> list[Finding]:
    out: list[Finding] = []
    seen = False
    for src in ctx.shell:
        for line, text in logical_lines(src):
            m = re.search(r"flagsmith\s+feature\s+variant\s+add\s+(?P<flag>\S+)(?P<rest>.*)", text)
            if m:
                seen = True
                if re.search(r"--key\b", m.group("rest")):
                    continue
                val = re.search(r"--value[ =](\"[^\"]*\"|'[^']*'|\S+)", m.group("rest"))
                value = val.group(1).strip("\"'") if val else ""
                key = slug(value) if value else f"{slug(m.group('flag'))}_variant"
                out.append(f("RF002", "Variation has no key", Status.FAIL, Severity.HIGH,
                             "A variation without a key records no exposures, so the experiment gets no data.",
                             f"Add --key {key}.", src, line, fixable=True,
                             meta={"fix": "add_key", "key": key}))
            elif re.search(r"flagsmith\s+feature\s+create\b.*--variants", text):
                seen = True
                out.append(f("RF002", "Variants set at create time", Status.WARNING, Severity.MEDIUM,
                             "--variants on `feature create` cannot set keys; variations without keys record no exposures.",
                             "Create the flag, then `feature variant add <flag> --value <v> --key <k> --weight 0`.", src, line))
    if not any(x.status == Status.FAIL for x in out):
        out.append(f("RF002", "Variation keys", Status.PASS if seen else Status.UNKNOWN, Severity.INFO,
                     "All variant-add commands found carry --key." if seen else
                     "No `flagsmith feature variant add` commands in the repo; keys live in Flagsmith and cannot be checked here.",
                     "None" if seen else "Verify with `flagsmith feature get <flag> --json`."))
    return out


# --- RF003 (event names) — corrected after the RF003 review (G1–G6) and the Phase 2.1 audit (D1–D4) -----------------
# Receivers. A trackEvent call counts as a Flagsmith conversion only when its receiver is established as the Flagsmith
# SDK from this file's own import/require/new/factory/alias statements, or is the conventional global `flagsmith`
# (script-tag / documented usage) that the file does not bind to anything else. Every binding site of a name in the
# file is collected (imports, declarations, function parameters, plain reassignments); a name whose sites disagree --
# reassigned to another value, shadowed in a nested scope, declared twice with different origins -- is "not
# established", because REFEREE does no scope or data-flow analysis. A receiver whose every binding is another
# third-party package (mixpanel-browser, ...) is not Flagsmith and is ignored. Anything not established is UNKNOWN:
# never a FAIL and never a patch.
_SDK_GLOBALS = {"flagsmith", "window.flagsmith", "globalThis.flagsmith", "self.flagsmith"}
_IDENT = r"[A-Za-z_$][\w$]{0,63}"
_MOD = r"""(['"])([^'"\n]{1,200})\2"""
_BIND_DEFAULT = re.compile(rf"\bimport\s+({_IDENT})\s*(?:,\s*(?:\{{[^}}]{{0,500}}\}}|\*\s*as\s+{_IDENT}))?\s*from\s*{_MOD}")
_BIND_NS = re.compile(rf"\bimport\s+\*\s*as\s+({_IDENT})\s*from\s*{_MOD}")
_BIND_NAMED = re.compile(rf"\bimport\s*(?:{_IDENT}\s*,\s*)?\{{([^}}]{{0,500}})\}}\s*from\s*{_MOD}")
_BIND_REQUIRE = re.compile(rf"\b(?:const|let|var)\s+({_IDENT})\s*=\s*require\s*\(\s*{_MOD}\s*\)")
_BIND_NEW = re.compile(rf"\b(?:const|let|var)\s+({_IDENT})\s*=\s*new\s+({_IDENT})\s*\(")
_BIND_FACTORY = re.compile(rf"\b(?:const|let|var)\s+({_IDENT})\s*=\s*(?:await\s+)?(?:{_IDENT}\.)?"
                           r"(?:useFlagsmith|createFlagsmithInstance)\s*\(")
_BIND_ALIAS = re.compile(rf"\b(?:const|let|var)\s+({_IDENT})\s*=\s*({_IDENT})\s*(?:;|\n|$)")
_BIND_ANY = re.compile(rf"\b(?:const|let|var|function|class)\s+({_IDENT})\b")
_PARAMS_FN = re.compile(r"\bfunction\b\s*\*?\s*[\w$]{0,64}\s*\(([^()]{0,300})\)")
_PARAMS_ARROW = re.compile(r"\(([^()]{0,300})\)\s*=>")
_PAREN_BLOCK = re.compile(r"\(([^()]{0,300})\)\s*\{")
_NOT_METHODS = frozenset({"if", "for", "while", "switch", "catch", "with", "function", "return", "typeof", "await"})
_CALL_CANDIDATE = re.compile(r"\s*(?:\(|<|\?\.)")   # what may follow `trackEvent` in a call
_GENERIC_TOKEN = re.compile(r"[<>]|[^\w$ \t\r\n,.|&\[\]'\"?:]")
MAX_UNPARSED_COUNTED = 1000  # non-call trackEvent tokens counted per file (the first one is always reported)
_TRACK_NAME = re.compile(r"\btrackEvent\b")
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")
_WS = " \t\r\n"
# words after which a bare `trackEvent(` is a call (expression context), not a declaration
_CALL_KEYWORDS = frozenset({"return", "await", "yield", "typeof", "void", "case", "else", "do", "in", "of",
                            "delete", "throw"})
_RECV_LOOKBACK = 256     # characters scanned backwards for a receiver (bounded, per occurrence)
_GENERIC_MAX = 128       # characters allowed for `<...>` type arguments (may span lines)
_GENERIC_DEPTH = 2       # nesting depth allowed: trackEvent<A<B>>(...)


def _is_flagsmith_module(mod: str) -> bool:
    return (mod == "flagsmith" or mod.startswith(("flagsmith/", "flagsmith-", "@flagsmith/"))
            or mod == "react-native-flagsmith")


def _module_kind(mod: str) -> str:
    if _is_flagsmith_module(mod):
        return "sdk"
    return "local" if mod.startswith((".", "/")) else "other"  # a local module may re-export the SDK


def _receiver_kinds(src: "Source", wanted: Iterable[str]) -> dict[str, str]:
    """name -> 'sdk' | 'other' | 'local' | 'mixed' for the receiver names in `wanted` (and the names they alias), from
    every binding site of the name in this file (matches inside comments/strings are ignored). 'mixed' means the sites
    disagree: the identity is not established. Keyword-led patterns (import/const/function/...) are scanned once;
    identifier-led ones (parameters, plain reassignment) only for the names that matter (Phase 2.2 D4)."""
    text = src.text
    sites: dict[str, list] = {}   # name -> list of kinds, or ("alias", other name) to resolve
    seen: set[int] = set()        # start offsets of names already recorded (each site is counted once)

    def add(name: str, pos: int, kind) -> None:
        if pos in seen or not src.in_code(pos):
            return
        seen.add(pos)
        sites.setdefault(name, []).append(kind)
    for rx in (_BIND_DEFAULT, _BIND_NS, _BIND_REQUIRE):
        for m in rx.finditer(text):
            add(m.group(1), m.start(1), _module_kind(m.group(3)))
    for m in _BIND_NAMED.finditer(text):
        base = m.start(1)
        for part in re.finditer(r"[^,]+", m.group(1)):
            bits = list(re.finditer(rf"{_IDENT}", part.group(0)))
            if bits:
                add(bits[-1].group(0), base + part.start() + bits[-1].start(), _module_kind(m.group(3)))
    for m in _BIND_FACTORY.finditer(text):
        add(m.group(1), m.start(1), "sdk")
    for m in _BIND_NEW.finditer(text):
        add(m.group(1), m.start(1), ("alias", m.group(2)))
    for m in _BIND_ALIAS.finditer(text):
        add(m.group(1), m.start(1), ("alias", m.group(2)))
    for m in _BIND_ANY.finditer(text):
        add(m.group(1), m.start(1), "local")
    params: list[tuple[int, str]] = []  # (offset, parameter list text) of functions, arrows and methods
    for rx in (_PARAMS_FN, _PARAMS_ARROW):
        params += [(m.start(1), m.group(1)) for m in rx.finditer(text)]
    for m in _PAREN_BLOCK.finditer(text):  # method shorthand `name(params) {` (not if/for/while/...)
        word, _ = _ident_back(text, _skip_ws_back(text, m.start() - 1, max(0, m.start() - 70)), max(0, m.start() - 70))
        if word and word not in _NOT_METHODS:
            params.append((m.start(1), m.group(1)))
    needed, done = set(wanted), set()
    while needed - done:  # resolve the wanted names and, transitively, the names they alias (bounded below)
        name = (needed - done).pop()
        done.add(name)
        if len(done) > 32:
            break
        word = re.escape(name)
        for off, plist in params:
            for q in re.finditer(rf"(?:^|,)\s*(?:\.\.\.)?({word})(?![\w$])", plist):
                add(name, off + q.start(1), "local")
        for m in re.finditer(rf"(?<![\w$.])({word})\s*=>", text):
            add(name, m.start(1), "local")
        for m in re.finditer(rf"(?<![\w$.])({word})\s*=(?![=>])\s*({_IDENT})?", text):
            add(name, m.start(1), ("alias", m.group(2)) if m.group(2) else "local")
        for k in sites.get(name, []):
            if isinstance(k, tuple):
                needed.add(k[1])

    resolved: dict[str, str] = {}

    def kind_of(name: str, depth: int = 0) -> str:
        if name in resolved:
            return resolved[name]
        if depth > 4:
            return "mixed"
        if name not in sites:
            return "sdk" if name == "flagsmith" else "local"  # the unbound conventional global, or unknown
        ks = set()
        for k in sites[name]:
            if isinstance(k, tuple):
                k = kind_of(k[1], depth + 1) if k[1] != name else "mixed"
            ks.add(k)
        out = ks.pop() if len(ks) == 1 else "mixed"
        resolved[name] = out
        return out
    return {name: kind_of(name) for name in sites}


def _receiver_kind(recv: Optional[str], kinds: dict[str, str]) -> str:
    """'sdk', 'other' (another library: ignored) or 'unknown' (not established)."""
    if recv is None:
        return "unknown"
    if recv in _SDK_GLOBALS:
        k = kinds.get("flagsmith") if recv == "flagsmith" else None
        return "sdk" if k in (None, "sdk") else ("other" if k == "other" else "unknown")
    if "." in recv:
        return "unknown"
    k = kinds.get(recv)
    return {"sdk": "sdk", "other": "other"}.get(k or "", "unknown")


def _skip_ws_back(text: str, i: int, lo: int, lex: Optional["LexMap"] = None) -> int:
    """Skip whitespace backwards, and comments too when the lexical map is given (so text inside a comment is never
    mistaken for a receiver or operator)."""
    while i >= lo and (text[i] in _WS or (lex is not None and lex.kind(i) == COMMENT)):
        i -= 1
    return i


def _ident_back(text: str, i: int, lo: int) -> tuple[str, int]:
    """The identifier ending at text[i] (scanning backwards, bounded by lo) and the index before it."""
    end = i
    while i >= lo and text[i] in _ID_CHARS:
        i -= 1
    word = text[i + 1:end + 1]
    return (word if word and not word[0].isdigit() else ""), i


def _receiver_back(text: str, start: int, lex: "LexMap") -> tuple[str, Optional[str]]:
    """Classify the text before a `trackEvent` token: ('member', receiver chain) for x.trackEvent / x?.trackEvent,
    ('bare', None) for a call in expression context, ('decl', None) for a declaration or another identifier's suffix,
    ('bad', None) when the receiver cannot be read within the bounded lookback."""
    lo = max(0, start - _RECV_LOOKBACK)
    i = _skip_ws_back(text, start - 1, lo, lex)
    if i < lo:
        return "bare", None
    if text[i] == ".":
        i -= 1
        if i >= lo and text[i] == "?":
            i -= 1
        segs = []
        for _ in range(4):  # at most 4 segments are read; a longer chain is never a plain SDK receiver
            i = _skip_ws_back(text, i, lo, lex)
            word, i = _ident_back(text, i, lo)
            if not word:
                return "bad", None
            segs.append(word)
            j = _skip_ws_back(text, i, lo, lex)
            if j >= lo and text[j] == "." and lex.kind(j) in (CODE, AMBIGUOUS):
                i = j - 1
                if i >= lo and text[i] == "?":
                    i -= 1
                continue
            break
        else:
            segs.append("...")  # longer than 4 segments
        return "member", ".".join(reversed(segs))
    if text[i] in _ID_CHARS:
        if "\n" in text[i + 1:start]:  # a new statement after an expression without `;` (ASI)
            return "bare", None
        word, _ = _ident_back(text, i, lo)
        return ("bare", None) if word in _CALL_KEYWORDS else ("decl", None)
    if text[i] == "*":   # `function* trackEvent` (generator declaration)
        return "decl", None
    return "bare", None


def _generic_end(text: str, k: int) -> Optional[int]:
    """Index after `<...>` type arguments starting at text[k] == '<' (bounded length and nesting), or None."""
    depth, j, end = 0, k, min(len(text), k + _GENERIC_MAX)
    while True:
        m = _GENERIC_TOKEN.search(text, j, end)
        if m is None:
            return None
        ch = m.group(0)
        if ch == "<":
            depth += 1
            if depth > _GENERIC_DEPTH:
                return None
        elif ch == ">":
            depth -= 1
            if depth == 0:
                return m.end()
        else:
            return None
        j = m.end()


def _event_calls(src: "Source") -> tuple[list[tuple["Call", Optional[str]]], list[int]]:
    """trackEvent calls in code (not comments, strings, templates or regex literals), with the receiver expression,
    plus the lines of in-code trackEvent tokens that are neither a call nor a declaration ("unparsed"). Accepted:
    `x.trackEvent(`, `x?.trackEvent(`, `x.trackEvent?.(`, a bare `trackEvent(` in expression context (including after
    return/await/yield/...), and TypeScript type arguments `trackEvent<T>(` / `<A<B>>` (up to 128 characters, may
    span lines). Declarations (`function trackEvent(`, methods `trackEvent(...) {`) are neither."""
    text, out, unparsed = src.text, [], []
    budget = len(text) + CALL_SCAN_SLACK
    n = len(text)
    for m in _TRACK_NAME.finditer(text):
        if not _CALL_CANDIDATE.match(text, m.end()):  # not followed by ( < ?. : a reference, key, import, ...
            if len(unparsed) < MAX_UNPARSED_COUNTED and src.in_code(m.start()):
                unparsed.append(src.line_of(m.start()))
            continue
        if not src.in_code(m.start()):
            continue
        k = m.end()
        while k < n and text[k] in _WS:
            k += 1
        if k < n and text[k] == "<":  # checked before the receiver lookback: invalid type arguments are cheap to reject
            g = _generic_end(text, k)
            if g is None:
                if len(unparsed) < MAX_UNPARSED_COUNTED:
                    unparsed.append(src.line_of(m.start()))
                continue
            k = g
            while k < n and text[k] in _WS:
                k += 1
        shape, recv = _receiver_back(text, m.start(), src.lex)
        if shape == "decl":
            continue
        if text.startswith("?.", k):
            k += 2
            while k < n and text[k] in _WS:
                k += 1
        if shape == "bad" or k >= n or text[k] != "(" or not src.in_code(k):
            if len(unparsed) < MAX_UNPARSED_COUNTED:  # a reference, assignment, typeof check, ... -- not resolved
                unparsed.append(src.line_of(m.start()))
            continue
        limit = k + 1 + budget
        args, stop = split_args(text, k + 1, limit)
        if stop >= limit and limit < n:
            src.incomplete = True
            break
        budget -= stop - (k + 1)
        if recv is None and text[stop:stop + 40].lstrip().startswith("{"):
            continue  # a method definition `trackEvent(name) { ... }`, not a call
        out.append((Call("trackEvent", src.line_of(m.start()), args), recv))
    return out, unparsed


def _ambiguity_line(src: "Source") -> Optional[int]:
    """First line from which this file's lexing cannot be trusted: 1 for any JSX file, else where the lexer lost sync."""
    if _JSX_CLOSING_TAG.search(src.text):
        return 1
    return src.line_of(src.lex.starts[-1]) if src.lex.ambiguous else None


def rf003_event_names(ctx: Context) -> list[Finding]:
    out: list[Finding] = []
    calls: list[tuple[Source, Call, str, bool]] = []  # (source, call, receiver kind, in ambiguous code)
    unparsed: list[tuple[Source, int]] = []           # (source, first line) of unparsed trackEvent tokens
    n_unparsed = 0
    for src in ctx.js:
        found, bad = _event_calls(src)
        wanted = {r for _, r in found if r and "." not in r}
        if any(r in _SDK_GLOBALS for _, r in found):
            wanted.add("flagsmith")
        kinds, amb = _receiver_kinds(src, wanted), _ambiguity_line(src)
        for c, recv in found:
            kind = _receiver_kind(recv, kinds)
            if kind != "other":
                calls.append((src, c, kind, amb is not None and c.line >= amb))
        if bad:
            unparsed.append((src, bad[0]))
            n_unparsed += len(bad)
    uses_exp = any(find_calls(s, "getExperimentFlag|useExperiment") for s in ctx.js)
    for src, line in unparsed:
        out.append(f("RF003", "trackEvent usage not parsed", Status.UNKNOWN, Severity.LOW,
                     "trackEvent appears in code here but not as a call REFEREE can read (for example a reference, "
                     "a typeof check, an assignment, or a call shape it does not support). Such a call could send any "
                     "event, so missing metric events are reported UNKNOWN rather than FAIL.",
                     "Review this usage manually.", src, line))
    if not calls:
        if unparsed:
            return out
        status, sev = (Status.WARNING, Severity.MEDIUM) if uses_exp else (Status.UNKNOWN, Severity.MEDIUM)
        return [f("RF003", "Conversion event", status, sev,
                  "No Flagsmith trackEvent(...) call found" + ("; experiment code exists but nothing records a conversion."
                                                               if uses_exp else " and no JS/TS experiment code detected."),
                  "Call trackEvent('<metric event>') where success happens.")]
    metric_lower = {m.lower(): m for m in ctx.metric_events}
    uncertain_all = bool(unparsed)   # an unresolved or unparsed call could send any metric event
    uncertain_for: set[str] = set()  # metric events an unconfirmed call may send
    literals: list[tuple[Source, Call, str]] = []
    for src, c, kind, amb in calls:
        lit = literal(c.args[0]) if c.args else None
        related = metric_lower.get(lit.lower()) if lit is not None else None
        if kind == "unknown":
            if lit is None or related:
                uncertain_all = uncertain_all or lit is None
                if related:
                    uncertain_for.add(related)
                out.append(f("RF003", "Event receiver not established", Status.UNKNOWN, Severity.LOW,
                             "This trackEvent call's receiver is not established as the Flagsmith SDK in this file "
                             "(for example a local wrapper module, `this.client`, a bare trackEvent, a parameter, or a "
                             "name that is reassigned or declared more than once). It is not compared with the metric"
                             f"{f' (it sends {lit!r})' if lit is not None else ''}.",
                             "Check that this call is the Flagsmith SDK and sends the metric's exact event name.",
                             src, c.line))
            continue
        if amb:
            uncertain_all = uncertain_all or lit is None
            if related:
                uncertain_for.add(related)
            out.append(f("RF003", "Event call in ambiguous code", Status.UNKNOWN, Severity.LOW,
                         "This trackEvent text is in code the scanner cannot reliably tell from JSX text, comments or "
                         "strings, so it is not treated as a confirmed call"
                         + (f" (it would send {lit!r}" + (f"; the metric expects {related!r})" if related and related != lit
                                                          else ")") if lit is not None else "") + ".",
                         "Review this line manually; no automatic fix is offered for ambiguous code.", src, c.line))
            continue
        if lit is None:
            uncertain_all = True
            out.append(f("RF003", "Dynamic event name", Status.UNKNOWN, Severity.LOW,
                         "The event name is not a single string literal (for example a variable, constant, function "
                         "parameter, template with ${...} or concatenation). REFEREE does not resolve such expressions, "
                         "so it cannot compare the name with the metric.",
                         "Check manually that the value equals the metric's event name, or pass it as a string literal.",
                         src, c.line))
        elif lit.startswith("$"):
            out.append(f("RF003", "Reserved event name", Status.FAIL, Severity.HIGH,
                         "Event names starting with $ are reserved by Flagsmith.", "Rename the event.", src, c.line))
        else:
            literals.append((src, c, lit))
    if not ctx.metric_events:
        out.append(f("RF003", "Event/metric match", Status.UNKNOWN, Severity.MEDIUM,
                     "No metric event supplied, so tracked names cannot be compared. Names are case-sensitive.",
                     "Re-run with --metric-event <name> (the event in your Flagsmith metric)."))
        return out
    matched = set()
    occurrences: dict[tuple[str, int, str], int] = {}  # (file, line, literal) -> quoted occurrences on that line

    def unique_on_line(src: Source, line: int, lit: str) -> bool:
        """The fix rewrites the first quoted occurrence on its line, so it is offered only when that is the only one.
        Counted once per (file, line, literal) -- a minified line is scanned once per distinct literal (Phase 2.1 D1)."""
        key = (src.rel, line, lit)
        if key not in occurrences:
            text = src.lines[line - 1] if 0 < line <= len(src.lines) else ""
            occurrences[key] = len(re.findall(rf"(['\"`]){re.escape(lit)}\1", text))
        return occurrences[key] == 1
    for src, c, lit in literals:
        if lit in ctx.metric_events:
            matched.add(lit)
        elif lit.lower() in metric_lower:
            want = metric_lower[lit.lower()]
            matched.add(want)
            # patch safety: the fix rewrites the quoted literal on this line, so it must be unambiguous there
            safe = "\\" not in c.args[0] and unique_on_line(src, c.line, lit)
            out.append(f("RF003", "Event name case mismatch", Status.FAIL, Severity.HIGH,
                         f"Code sends '{lit}' but the metric expects '{want}'. Matching is case-sensitive, so conversions are not counted.",
                         f"Change the event to '{want}'." + ("" if safe else " (No automatic fix: the literal is not "
                                                             "unique on this line or contains escapes.)"),
                         src, c.line, fixable=safe,
                         meta={"fix": "replace_literal", "old": lit, "new": want} if safe else {}))
        else:
            out.append(f("RF003", "Event not used by any metric", Status.WARNING, Severity.LOW,
                         f"'{lit}' does not match any supplied metric event ({', '.join(ctx.metric_events)}).",
                         "Ignore if intentional.", src, c.line))
    for m in ctx.metric_events:
        if m in matched:
            continue
        if uncertain_all or m in uncertain_for:
            count = f"{n_unparsed}" if n_unparsed < MAX_UNPARSED_COUNTED else f"{MAX_UNPARSED_COUNTED} or more"
            why = (f" {count} trackEvent occurrence(s) could not be parsed as calls (first: "
                   f"{unparsed[0][0].rel}:{unparsed[0][1]})." if unparsed else "")
            out.append(f("RF003", "Metric event not established", Status.UNKNOWN, Severity.MEDIUM,
                         f"No confirmed Flagsmith trackEvent call sends '{m}', but some calls could not be resolved "
                         "(dynamic names, unestablished receivers, unparsed usages or ambiguous code), so REFEREE "
                         f"cannot tell whether it is sent.{why}",
                         f"Review the unresolved trackEvent usages listed above, or send '{m}' as a string literal."))
        else:
            out.append(f("RF003", "Metric event never tracked", Status.FAIL, Severity.HIGH,
                         f"No Flagsmith trackEvent call in the scanned repository sends '{m}'. Events sent by other "
                         "services, repositories or unscanned languages are not visible to REFEREE.",
                         f"Add trackEvent('{m}') where the conversion happens."))
    if not any(x.status == Status.FAIL for x in out) and matched:
        out.append(f("RF003", "Event/metric match", Status.PASS, Severity.INFO,
                     f"Tracked event(s) exactly match metric event(s): {', '.join(sorted(matched))}.", "None"))
    return out


def _is_node_server(src: Source) -> bool:
    return "@flagsmith/nodejs" in src.text


def identify_lines(src: Source) -> list[int]:
    """Lines where the user is identified: identify(...) or an `identity` option inside flagsmith init(...)."""
    lines = [c.line for c in find_calls(src, "identify")]
    for c in find_calls(src, "init"):
        if any(re.search(r"\bidentity\s*:", a) for a in c.args):
            lines.append(c.line)
    return sorted(lines)


def rf004_identify_order(ctx: Context) -> list[Finding]:
    out: list[Finding] = []
    exp_files = [(s, find_calls(s, "getExperimentFlag|useExperiment")) for s in ctx.js]
    exp_files = [(s, c) for s, c in exp_files if c]
    if not exp_files:
        return [f("RF004", "Identify before experiment flag", Status.UNKNOWN, Severity.MEDIUM,
                  "No getExperimentFlag/useExperiment call found in JS/TS.", "None")]
    identify_anywhere = any(identify_lines(s) for s in ctx.js)
    for src, calls in exp_files:
        first = min(calls, key=lambda c: c.line)
        if _is_node_server(src):
            bad = [c for c in calls if c.name == "getExperimentFlag" and len(c.args) < 2]
            for c in bad:
                out.append(f("RF004", "Server flag without identity", Status.FAIL, Severity.HIGH,
                             "The Node SDK takes the identity as the 2nd argument: getExperimentFlag(flag, identity).",
                             "Pass the user's identifier.", src, c.line))
            if not bad:
                out.append(f("RF004", "Server flag has identity", Status.PASS, Severity.INFO,
                             "Every getExperimentFlag call passes an identity argument (whether it is the SAME identity used for events is not checked).",
                             "None", src, first.line, heuristic=True))
            continue
        ids = identify_lines(src)
        if ids:
            if min(ids) > first.line:
                out.append(f("RF004", "Identify after experiment flag", Status.WARNING, Severity.MEDIUM,
                             "identify appears after the first experiment-flag call in this file (textual order only; async flows may differ).",
                             "Identify the user first, then get the experiment flag.", src, first.line, heuristic=True))
            else:
                out.append(f("RF004", "Identify before experiment flag", Status.PASS, Severity.INFO,
                             "HEURISTIC: identify precedes the first experiment-flag call in this file by line order. Control flow, "
                             "separate functions and async timing are not analysed.", "None", src, first.line, heuristic=True))
        elif identify_anywhere:
            out.append(f("RF004", "Identify order not provable", Status.UNKNOWN, Severity.MEDIUM,
                         "identify exists only in other file(s). Identity set elsewhere is NOT counted as a pass: the data flow between files is not established.",
                         "Confirm identify runs before this flag is read.", src, first.line))
        else:
            out.append(f("RF004", "User never identified", Status.FAIL, Severity.HIGH,
                         "No identify(...) call or init identity anywhere. Exposures and conversions are joined per identity.",
                         "Call identify(<stable user id>) before getting the experiment flag.", src, first.line))
    return out


_DECL_LINE_RE = re.compile(r"\s*(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(.*)")


def _declarations(src: Source) -> dict[str, tuple[list[int], list[str]]]:
    """name -> (ascending line numbers, right-hand sides) of `const|let|var name = ...` lines; built once per file."""
    if src._decls is None:
        decls: dict[str, tuple[list[int], list[str]]] = {}
        for i, ln in enumerate(src.lines):
            m = _DECL_LINE_RE.match(ln)
            if m:
                lines, rhs = decls.setdefault(m.group(1), ([], []))
                lines.append(i + 1)
                rhs.append(m.group(2))
        src._decls = decls
    return src._decls


def _decl_is_random(src: Source, name: str, before_line: int) -> Optional[int]:
    """Line of a `const|let|var name = <generator>` declared above `before_line`, if any. As before, only the nearest
    declaration of `name` at or above `before_line` counts; it is now found by binary search in a per-file index
    instead of walking every preceding line for each call."""
    entry = _declarations(src).get(name)
    if not entry:
        return None
    lines, rhs = entry
    k = bisect_right(lines, min(before_line, len(src.lines))) - 1
    if k < 0:
        return None
    return lines[k] if RANDOM_RE.search(rhs[k]) else None


def rf005_identity_stability(ctx: Context) -> list[Finding]:
    """Heuristic: spots generated identities at call sites. It cannot prove an identity is stable."""
    out: list[Finding] = []
    checked = False
    for src in ctx.js:
        id_args: list[tuple[Call, str, bool]] = []
        node = _is_node_server(src)  # once per file: it searches the whole text (was evaluated for every call)
        for c in find_calls(src, "getExperimentFlag"):
            if node and len(c.args) >= 2:
                id_args.append((c, c.args[1], True))
        for c in find_calls(src, "identify"):
            if c.args:
                id_args.append((c, c.args[0], False))
        for c, arg, per_eval in id_args:
            checked = True
            via_var = None
            if RANDOM_RE.search(arg):
                generated = True
            elif re.fullmatch(r"[A-Za-z_$][\w$]*", arg.strip()):
                via_var = _decl_is_random(src, arg.strip(), c.line)
                generated = via_var is not None
            else:
                generated = False
            if not generated:
                continue
            how = f" (variable '{arg.strip()}' assigned from a generator on line {via_var})" if via_var else ""
            if per_eval and not via_var:
                out.append(f("RF005", "Random identity per evaluation", Status.FAIL, Severity.HIGH,
                             "HEURISTIC: a fresh generated identity on each call means exposures never join to conversions.",
                             "Use the user's stable identifier (or a persisted anonymous GUID).", src, c.line, heuristic=True))
            else:
                out.append(f("RF005", "Generated identity", Status.WARNING, Severity.MEDIUM,
                             f"HEURISTIC: identity comes from a generator{how}. Fine only if created once per user, persisted and reused for events.",
                             "Persist the anonymous GUID (cookie/localStorage) and reuse it for exposures and events.", src, c.line, heuristic=True))
    if not out:
        out.append(f("RF005", "Identity stability", Status.PASS if checked else Status.UNKNOWN, Severity.INFO,
                     "HEURISTIC: no generated identities spotted at identify/flag call sites; stability across exposure and events is not proven." if checked
                     else "No identify/getExperimentFlag call sites with identities found.", "None", heuristic=checked))
    return out


# ---- RF006 helpers: where is `process.exit()` and can `await` be inserted safely? ----

def _block_kinds_at(text: str, offset: int) -> list[str]:
    """Kinds of the braces enclosing `offset`: 'async_fn', 'fn', 'control' or 'other'. Heuristic scanner
    that skips strings, template literals and comments (regex literals are not handled)."""
    stack: list[str] = []
    i, n, boundary, quote = 0, len(text), 0, None
    while i < min(offset, n):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif text.startswith("//", i):
            i = text.find("\n", i) if text.find("\n", i) != -1 else n
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = (j + 2) if j != -1 else n
            continue
        elif ch in "'\"`":
            quote = ch
        elif ch == "{":
            header = text[boundary:i].strip()
            if re.match(r"(if|for|while|switch|catch|with)\b", header) or re.search(r"\b(else|try|do|finally)$", header):
                kind = "control"
            elif header.endswith("=>") or re.search(r"\bfunction\b[^{]*\)$", header) or \
                    re.search(r"^(?:async\s+)?[\w$.]+\s*\([^)]*\)$", header):
                kind = "async_fn" if re.search(r"\basync\b", header) else "fn"
            else:
                kind = "other"
            stack.append(kind)
            boundary = i + 1
        elif ch == "}":
            if stack:
                stack.pop()
            boundary = i + 1
        elif ch == ";":
            boundary = i + 1
        i += 1
    return stack


def _module_type(ctx: Context, rel: str) -> str:
    suffix = Path(rel).suffix
    if suffix in {".mjs", ".mts"}:
        return "esm"
    if suffix in {".cjs", ".cts"}:
        return "cjs"
    d = Path(rel).parent
    for cand in [d, *d.parents]:
        key = (cand / "package.json").as_posix() if cand.as_posix() != "." else "package.json"
        if key in ctx.pkgs:
            t = ctx.pkgs[key].get("type")
            if suffix in {".js", ".jsx"}:
                return "esm" if t == "module" else "cjs"
            return "unknown"  # .ts/.tsx depend on tsconfig/bundler
    return "cjs" if suffix == ".js" else "unknown"


def _safe_flush_insertion(ctx: Context, src: Source, exit_line: int) -> tuple[bool, str]:
    """Decide whether inserting `await <flush>` immediately before the process.exit line is syntactically safe."""
    line = src.lines[exit_line - 1]
    if not line.strip().startswith("process.exit("):
        return False, "process.exit() is not a standalone statement on its own line (e.g. inside an arrow callback)."
    prev = next((l for l in reversed(src.lines[:exit_line - 1]) if l.strip()), "")
    if re.match(r"\s*(?:\}\s*)?(if|else|for|while)\b[^{;]*$", prev) or re.search(r"(=>|\belse)\s*$", prev):
        return False, "process.exit() is the body of a brace-less control statement; inserting before it would change behaviour."
    offset = sum(len(l) + 1 for l in src.lines[:exit_line - 1])
    kinds = _block_kinds_at(src.text, offset)
    fns = [k for k in kinds if k in {"async_fn", "fn"}]
    if fns:
        if fns[-1] == "async_fn":
            return True, ""
        return False, "process.exit() is inside a non-async function; `await` would be a syntax error."
    mt = _module_type(ctx, src.rel)
    if mt == "esm":
        return True, ""
    return False, (f"process.exit() is at top level of a {'CommonJS' if mt == 'cjs' else 'module-type-unknown'} file; "
                   "top-level await is only valid in ES modules.")


def code_search(src: Source, pattern: "re.Pattern[str]") -> Optional["re.Match[str]"]:
    """First match of `pattern` that starts in code (see Source.in_code), or None."""
    for m in pattern.finditer(src.text):
        if src.in_code(m.start()):
            return m
    return None


def _flag_var(src: Source) -> str:
    m = re.search(r"\b(\w+)\.(?:getExperimentFlag|trackEvent)\s*\(", src.text)
    return m.group(1) if m else "flagsmith"


def rf006_flush(ctx: Context) -> list[Finding]:
    out: list[Finding] = []
    relevant = [s for s in ctx.js if find_calls(s, "getExperimentFlag|trackEvent|useExperiment")]
    if not relevant:
        return [f("RF006", "Event flush", Status.UNKNOWN, Severity.MEDIUM,
                  "No JS/TS experiment code found. Python needs EventProcessorConfig(max_buffer_items=1) in scripts (not scanned).", "None")]
    repo_flush = any(code_search(s, FLUSH_RE) for s in ctx.js)  # a commented-out flush is not a flush
    for src in relevant:
        is_script = (src.text.startswith("#!") or "process.exit(" in src.text or
                     any(p in {"scripts", "simulate", "seed", "traffic"} for p in Path(src.rel).parts))
        node = _is_node_server(src)
        call = f"await {_flag_var(src)}." + ("close()" if node else "flushEvents()") + ";"
        if code_search(src, FLUSH_RE):
            out.append(f("RF006", "Events flushed", Status.PASS, Severity.INFO,
                         "HEURISTIC: a flush/close call exists in this file; whether every exit path reaches it is not analysed.",
                         "None", file=src.rel, heuristic=True))
        elif is_script:
            exit_line = next((i + 1 for i, ln in enumerate(src.lines) if "process.exit(" in ln), None)
            safe, why = (False, "no process.exit() call found to anchor an automatic insertion.")
            if exit_line:
                safe, why = _safe_flush_insertion(ctx, src, exit_line)
            remediation = (f"Add `{call}` before the process exits." if safe else
                           f"Recommendation only (auto-fix disabled: {why}) Flush before exit, e.g. `{call}` inside an async function.")
            out.append(f("RF006", "Script exits without flushing events", Status.FAIL, Severity.HIGH,
                         "SDKs send events in batches; a script that exits first loses buffered exposures and conversions.",
                         remediation, src, exit_line, fixable=safe,
                         meta={"fix": "insert_before", "text": call} if safe else {"autofix_blocked": why}, heuristic=True))
        elif not repo_flush:
            out.append(f("RF006", "No flush anywhere", Status.WARNING, Severity.LOW,
                         "Long-running apps flush on an interval, but SSR responses and unloads should flush explicitly.",
                         "Call flushEvents() before SSR responds or the page unloads.", file=src.rel))
    return out


RULES = [rf001_sdk_version, rf002_variation_keys, rf003_event_names,
         rf004_identify_order, rf005_identity_stability, rf006_flush]


# Rules whose evidence comes from JS/TS lexing (calls, flushes, comparisons). RF001 (manifests) and RF002 (shell) do not.
_LEX_DEPENDENT_RULES = frozenset({"RF003", "RF004", "RF005", "RF006", "LF001", "LF002"})


def _distrust_ambiguous_pass(x: Finding, ambiguous_from: dict[str, int]) -> Finding:
    """Phase 1.4.3: a PASS that may rest on a lexically AMBIGUOUS span becomes UNKNOWN -- one in an ambiguous file at
    or after the line where ambiguity starts (or with no line), or one aggregated across files (no file). A PASS in
    an ambiguous file but before that line rests only on cleanly lexed code and is kept. FAIL and WARNING are
    unchanged (never positive evidence)."""
    if x.status != Status.PASS or x.rule_id not in _LEX_DEPENDENT_RULES:
        return x
    if x.file is None:
        where = ", ".join(f"{rel} (from line {ln})" for rel, ln in sorted(ambiguous_from.items()))
    elif x.file in ambiguous_from and (x.line is None or x.line >= ambiguous_from[x.file]):
        where = f"{x.file} (from line {ambiguous_from[x.file]})"
    else:
        return x
    return x.model_copy(update={"status": Status.UNKNOWN, "explanation": (
        f"{x.explanation} Not trusted: {where} is lexically ambiguous, so this evidence may come from text the "
        "scanner cannot tell from code.")})


def scan(root: Path, metric_events: Optional[list[str]] = None,
         exclude: Optional[Iterable[str]] = None,
         extra_rules: Iterable[Callable[[Context], list[Finding]]] = ()) -> ScanReport:
    """Scan `root`. `exclude` holds paths relative to the root (see normalize_excludes); invalid values raise ValueError.
    `extra_rules` run on the same context after the built-in rules (used by the live experiment audit).

    Every path that could hold relevant evidence but was not read becomes an RF000 UNKNOWN finding, so the
    verdict can never call the evidence complete while something went unread."""
    limits: dict = {"counts": {}, "placeholders": {}}
    token = _LIMITS.set(limits)
    try:
        return _scan(root, metric_events, exclude, extra_rules, limits)
    finally:
        _LIMITS.reset(token)


def _scan(root: Path, metric_events: Optional[list[str]], exclude: Optional[Iterable[str]],
          extra_rules: Iterable[Callable[[Context], list[Finding]]], limits: dict) -> ScanReport:
    skipped: Skipped = []
    excludes = normalize_excludes(exclude)
    ctx = build_context(Path(root), metric_events or [], excludes, skipped)
    findings = [x for rule in [*RULES, *extra_rules] for x in rule(ctx)]
    findings += [f("RF000", "Path not read", Status.UNKNOWN, Severity.MEDIUM,
                   f"Not read: {why}. Evidence it may contain was not audited.",
                   "Make it a readable regular UTF-8 file inside the repository, exclude it explicitly with "
                   "--exclude, or review it and accept this finding.", file=rel)
                 for rel, why in skipped]
    # files whose call arguments could not all be parsed within the budget: never presented as fully audited
    findings += [f("RF000", "Analysis incomplete", Status.UNKNOWN, Severity.MEDIUM,
                   "Some calls in this file were not analysed: parsing their arguments exceeded the per-file budget "
                   "(for example, many calls without a closing parenthesis). Findings for this file are partial.",
                   "Review the file manually, exclude it explicitly with --exclude, or review it and accept this "
                   "finding.", file=s.rel)
                 for s in ctx.sources if s.incomplete]
    # JavaScript files where the lexer lost sync: comments/strings there cannot be told from code
    findings += [f("RF000", "Lexical analysis ambiguous", Status.UNKNOWN, Severity.MEDIUM,
                   "From this line on the scanner cannot reliably tell code from comments, strings or regex "
                   "literals (for example an unterminated string, or JSX text containing a quote). Calls found "
                   "there are still analysed as code and LF002 comparisons there are UNKNOWN; neither is "
                   "trusted.",
                   "Review the file from this line manually, exclude it explicitly with --exclude, or review it "
                   "and accept this finding.", s, s.line_of(s.lex.starts[-1]))
                 for s in ctx.js if s.lex.ambiguous]
    # Phase 1.6 (P16-F1): JSX is not parsed. Text between tags is lexed as code, so a call or comparison written as
    # text could support a PASS -- even before the line where lexing loses sync, or with no loss of sync at all.
    # Any JSX closing tag makes the whole file's lexing-dependent PASS findings UNKNOWN.
    jsx_from = {}
    for s in ctx.js:
        m = _JSX_CLOSING_TAG.search(s.text)
        if m:
            jsx_from[s.rel] = s.line_of(m.start())
            findings.append(f("RF000", "JSX not analysed", Status.UNKNOWN, Severity.MEDIUM,
                              "This file contains JSX (a closing tag on this line). REFEREE does not parse JSX: text "
                              "between tags is read as code, so calls or comparisons written as text could look real. "
                              "Pass results from calls, flushes and comparisons in this file are reported UNKNOWN. "
                              "(An HTML closing tag inside an ordinary string also triggers this.)",
                              "Review the file manually, exclude it explicitly with --exclude, or review it and accept "
                              "this finding.", s, jsx_from[s.rel]))
    if limits["placeholders"]:
        findings = _summarise_overflow(findings, limits)
    ambiguous_from = {s.rel: s.line_of(s.lex.starts[-1]) for s in ctx.js if s.lex.ambiguous}
    ambiguous_from.update({rel: 1 for rel in jsx_from})  # whole file
    if ambiguous_from:
        findings = [_distrust_ambiguous_pass(x, ambiguous_from) for x in findings]
    return ScanReport(root=str(ctx.root), files_scanned=len(ctx.sources), metric_events=ctx.metric_events,
                      findings=findings, skipped=[f"{rel}: {why}" for rel, why in skipped], excluded=excludes)
