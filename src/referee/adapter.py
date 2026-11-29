"""Flagsmith adapter (CLI-based). Isolated so the results schema can be wired in once verified.

Only endpoints documented in Flagsmith's "Set up with a coding agent" page are used.
The results JSON schema is NOT documented, so nothing here assumes field names: raw data is
preserved (secrets redacted) and `decision` stays None until a verified mapping is added.

Subprocess policy (Phase 1.2):
  * the CLI is resolved with shutil.which, so Windows `.cmd`/`.bat` shims (npm installs) are found
    and launched by full path, with an argument list and never `shell=True`;
  * a batch launcher is run by cmd.exe, which re-parses its arguments, so every argument passed to
    one must match a strict allow-list (no shell metacharacters, quotes, `%` or whitespace);
  * output is decoded as UTF-8 with invalid bytes replaced by U+FFFD (deterministic, never raises);
  * everything shown to a user is passed through `sanitize_text` first; raw output is never returned.
"""
from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from pydantic import BaseModel, Field

from .models import FlagsmithDecision

Runner = Callable[[list[str], Optional[str]], "subprocess.CompletedProcess[str]"]

REDACTED = "[REDACTED]"
TIMEOUT_SECONDS = 60

# --- secret redaction -------------------------------------------------------------------------
# Dict keys whose values are always redacted.
SECRET_KEY_RE = re.compile(r"(?i)(api[_-]?key|token|secret|authorization|password|credential|environment[_-]?key)")

_SCHEMES = r"(?:api[_-]?key|bearer|token|basic)"
# Header names whose whole value (to end of line) is a credential, when written as `Name: value`.
_HEADERS = r"(?:proxy-)?authorization|x-api-key|api-key|x-auth-token|x-environment-key|cookie|set-cookie"
# Secret words; a label is any identifier that has one of them as a whole `_`/`-` separated component
# (or two adjacent components), e.g. token, api_key, FLAGSMITH_API_KEY, bearer_token, secret_key, csrftoken.
# The check runs in Python over the components, so matching stays linear on hostile input.
_WORDS_RE = re.compile(r"(?i)api_?key|apikey|token|secret|password|passwd|pwd|passphrase|credentials?|authorization"
                       r"|server_?key|environment_?key|env_?key|private_?key|access_?key|client_?secret|csrftoken|cookie"
                       r"|sessionid|session_?id|session_?token")
# Weak words name a credential only sometimes (`key=buy_now` is a Flagsmith variation key, `auth=disabled` a mode):
# a value after a weak label is redacted only when it looks like a token (see _token_like).
_WEAK_WORDS = {"pass", "auth", "key"}
# A credential word followed by one of these describes the credential rather than holding it
# (token_count, token_type, password_policy, token_endpoint).
_BENIGN_SUFFIXES = {"count", "type", "types", "policy", "endpoint", "url", "uri", "gate", "name", "length", "ttl",
                    "expiry", "expires", "lifetime", "limit", "format", "header", "field", "param", "prefix",
                    "enabled", "required", "mode", "kind", "id_type"}
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
# =, :, =>, -> and URL-encoded = (%3D); (?!\s): no backtracking into the whitespace before a value
_SEP = r"\s*(?:=>|->|%3[dD]|[:=])\s*(?!\s)"
_DONE = rf"(?:{_SCHEMES}[ \t:]+)?[\"']?\[REDACTED\]"  # a value already redacted by an earlier rule

# `label <sep>` only; the value is matched separately at the end of this match. Starting only at an identifier
# boundary, with one unbounded character class, keeps this linear.
_LABEL_SEP_RE = re.compile(rf"""(?<![\w\-])["']?([A-Za-z0-9_\-]+)["']?{_SEP}""")
_DONE_RE = re.compile(rf"""(?i){_DONE}""")
_QUOTED_VALUE_RE = re.compile(r"""(["'])(?:\\.|(?!\1)[^\\\r\n])*\1""")  # escape-aware quoted string
_BARE_VALUE_RE = re.compile(rf"""(?i)(?:{_SCHEMES}(?:[ \t]+|:[ \t]*))?["']?[^\s"',;&}}\]]+""")


@functools.lru_cache(maxsize=4096)
def _label_kind(label: str) -> Optional[str]:
    """"strong" if a `_`/`-`/camelCase component (or two adjacent ones) is a credential word (accessToken,
    FLAGSMITH_API_KEY, secretKey, bearer_token); "weak" if one is a weak word (db_pass, clientAuth, key); None
    otherwise, or when the name only describes a credential (token_count, key_type)."""
    parts = [p.lower() for chunk in re.split(r"[_-]+", label) for p in _CAMEL.split(chunk) if p]
    if not parts or (len(parts) > 1 and parts[-1] in _BENIGN_SUFFIXES):
        return None
    pairs = [a + "_" + b for a, b in zip(parts, parts[1:])]
    if any(_WORDS_RE.fullmatch(p) for p in parts + pairs):
        return "strong"
    return "weak" if any(p in _WEAK_WORDS for p in parts) else None


def _is_secret_label(label: str) -> bool:
    return _label_kind(label) == "strong"


_PROSE_WORDS = {"not", "none", "null", "nil", "missing", "invalid", "expired", "required", "unset", "empty", "true",
                "false", "provided", "configured", "undefined", "n/a", "ok"}
_PROSE_HEAD = re.compile(r"([A-Za-z/]+)(?=$|[ \t\r\n,;.)])")


def _token_like(word: str) -> bool:
    w = word.strip("()[]{},;.'\"")
    return (len(w) >= 16 or (re.search(r"[A-Za-z]", w) is not None and re.search(r"\d", w) is not None)
            or re.search(r"[!#$%*+/=~^|<>]", w) is not None)


def _is_prose(text: str, start: int) -> bool:
    """A value is prose (left readable) only if it starts with a known prose word followed by a delimiter and
    nothing token-like follows on the same line: `Secret: not configured`, not `password: Invalid!K`."""
    m = _PROSE_HEAD.match(text, start)
    if not m or m.group(1).lower() not in _PROSE_WORDS:
        return False
    # Look at most _PROSE_WINDOW characters ahead (keeps redaction linear); a longer line is not "prose".
    end = text.find("\n", start, start + _PROSE_WINDOW)
    if end == -1:
        if len(text) - start > _PROSE_WINDOW:
            return False
        end = len(text)
    return not any(_token_like(w) for w in text[m.end():end].split())


_PROSE_WINDOW = 200


def _redact_labelled_values(text: str) -> str:
    """`name: value`, `name=value`, `name => value` (quoted, escaped or bare) where `name` is a credential label."""
    out, pos = [], 0
    for m in _LABEL_SEP_RE.finditer(text):
        start = m.end()
        kind = _label_kind(m.group(1)) if m.start() >= pos else None
        if kind is None or _DONE_RE.match(text, start):
            continue
        if kind == "weak":  # redact only a token-like value; keep `key=buy_now`, `auth=disabled`
            v = _QUOTED_VALUE_RE.match(text, start) or _BARE_VALUE_RE.match(text, start)
            if not v or not _token_like(v.group(0)[1:-1] if v.re is _QUOTED_VALUE_RE else v.group(0)):
                continue
            q = v if v.re is _QUOTED_VALUE_RE else None
            out += [text[pos:start]] + ([q.group(1), REDACTED, q.group(1)] if q else [REDACTED])
            pos = v.end()
            continue
        vstart = start + (1 if text[start:start + 1] in ("'", '"') else 0)
        if _is_prose(text, vstart):
            continue
        head = _PROSE_HEAD.match(text, vstart)
        if head and head.group(1).lower() in _PROSE_WORDS:
            # starts like prose but something token-like follows on the line: redact the rest of the line
            eol = text.find("\n", start)
            eol = len(text) if eol == -1 else eol
            out += [text[pos:start], REDACTED]
            pos = eol
            continue
        q = _QUOTED_VALUE_RE.match(text, start)
        if q:
            out += [text[pos:start], q.group(1), REDACTED, q.group(1)]
            pos = q.end()
            continue
        b = _BARE_VALUE_RE.match(text, start)
        if b:
            out += [text[pos:start], REDACTED]
            pos = b.end()
    out.append(text[pos:])
    return "".join(out)


# label + blanks, with the following word only looked at (not consumed), so `password token Zq9` still sees `token Zq9`
_SPACE_PAIR_RE = re.compile(r"(?<![\w\-])([A-Za-z0-9_\-]+)[ \t]+(?=(\S+))")
_XML_RE = re.compile(r"<([A-Za-z][\w\-.:]{0,63})>([^<\r\n]{1,4096})</\1>")
_ALNUM = re.compile(r"[A-Za-z0-9]")


def _redact_space_separated(text: str) -> str:
    """`FLAGSMITH_API_KEY Zq9...` / `the token Zq9... was revoked`: a token-like word right after a strong label."""
    out, pos = [], 0
    for m in _SPACE_PAIR_RE.finditer(text):
        word = m.group(2)
        if (m.start() < pos or word.startswith(REDACTED) or _ALNUM.search(word) is None  # `=>`, `:` are separators
                or _label_kind(m.group(1)) != "strong" or not _token_like(word)):
            continue
        out += [text[pos:m.end()], REDACTED]
        pos = m.end() + len(word)
    out.append(text[pos:])
    return "".join(out)


def _redact_xml(text: str) -> str:
    """`<password>K</password>`: element content under a credential name (weak names: token-like content only)."""
    def repl(m: re.Match[str]) -> str:
        kind = _label_kind(m.group(1))
        if kind is None or m.group(2) == REDACTED or (kind == "weak" and not _token_like(m.group(2))):
            return m.group(0)
        return f"<{m.group(1)}>{REDACTED}</{m.group(1)}>"
    return _XML_RE.sub(repl, text)


_SECRET_PATTERNS: list[tuple[re.Pattern[str], Callable[[re.Match[str]], str]]] = [
    # 1. credential headers: everything to end of line is the secret. A leading auth scheme stays readable
    #    only when a plain value follows it (`Authorization: Api-Key [REDACTED]`); any other shape
    #    (`Api-Key "K"`, `Api-Key: K`, `"Api-Key" K`) is redacted whole.
    # (A quote may precede the header name, as in curl -H "Cookie: ..."; a JSON key "Cookie": never matches
    # because the name must be followed directly by optional blanks and ':'.)
    (re.compile(rf"""(?im)(?<![\w\-])((?:{_HEADERS})[ \t]*:[ \t]*)(?![ \t])(?!{_DONE})(?:({_SCHEMES})[ \t]+(?=[^\s"':,]))?([^\r\n]+)"""),
     lambda m: m.group(0) if _is_prose(m.string, m.end(1)) else
     f"{m.group(1)}{m.group(2) + ' ' if m.group(2) else ''}{REDACTED}"),
    # 2./3. labelled values are handled by _redact_labelled_values (see sanitize_text)
    # 4. bare auth scheme anywhere: Bearer abc123... (value must contain a digit, so prose is left alone)
    (re.compile(rf"""(?i)\b({_SCHEMES})(\s+)(?!\[REDACTED\])(?=[A-Za-z._~+/=\-]*\d)([A-Za-z0-9._~+/=\-]{{8,}})"""),
     lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}"),
    # 5. Flagsmith server-side environment keys: ser.<key>
    (re.compile(r"\bser\.[A-Za-z0-9_\-]{6,}"), lambda m: REDACTED),
    # 6. key-shaped segment after environments/ in an API path (names such as `production` are left alone)
    (re.compile(r"(?i)(\benvironments/)([A-Za-z0-9]{16,}|ser\.[A-Za-z0-9_\-]+)(?=[/\s\"'?#]|$)"),
     lambda m: f"{m.group(1)}{REDACTED}"),
]


def sanitize_text(text: str, known_secrets: Iterable[str] = ()) -> str:
    """Redact credentials from free text. Labels stay readable; complete secret values are removed.

    `known_secrets` are exact values (e.g. the environment key the caller supplied) that are redacted
    wherever they appear, regardless of context.
    """
    for secret in sorted({s for s in known_secrets if s and len(s) >= 4}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    header, *rest = _SECRET_PATTERNS
    text = header[0].sub(header[1], text)
    text = _redact_labelled_values(text)
    text = _redact_xml(text)
    text = _redact_space_separated(text)
    for pattern, repl in rest:
        text = pattern.sub(repl, text)
    return text


def sanitize(obj: Any, known_secrets: Iterable[str] = ()) -> Any:
    known = tuple(known_secrets)
    if isinstance(obj, dict):
        def secret(k: Any, v: Any) -> bool:
            kind = _label_kind(str(k)[:256])
            return (SECRET_KEY_RE.search(str(k)) is not None or kind == "strong"
                    or (kind == "weak" and isinstance(v, str) and _token_like(v)))
        return {k: (REDACTED if secret(k, v) else sanitize(v, known)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize(v, known) for v in obj]
    if isinstance(obj, str):
        return sanitize_text(obj, known)
    return obj


# --- subprocess execution ---------------------------------------------------------------------
BATCH_SUFFIXES = (".cmd", ".bat")
# cmd.exe re-parses batch arguments: allow only characters with no meaning to it.
_SAFE_BATCH_ARG = re.compile(r"^[A-Za-z0-9_.,/:=@+\-]+$")


class UnsafeArgument(ValueError):
    pass


def decode_output(data: Optional[bytes]) -> str:
    """UTF-8 with invalid byte sequences replaced by U+FFFD: deterministic and never raises."""
    if not data:
        return ""
    return data.decode("utf-8", errors="replace")


# cmd.exe also parses the launcher path itself: `&`, `|`, `<`, `>`, `^`, `%`, `!` or `"` in a PATH directory would
# split or expand the command line. Spaces and parentheses are safe because the path is quoted when needed.
_UNSAFE_BATCH_PATH = re.compile(r'[&|<>^%!"\x00-\x1f]')


def check_batch_args(argv: list[str]) -> None:
    exe = argv[0]
    if os.name == "nt" and exe.lower().endswith(BATCH_SUFFIXES):
        if _UNSAFE_BATCH_PATH.search(exe):
            raise UnsafeArgument("refusing to run a Windows batch launcher whose path contains shell metacharacters")
        for arg in argv[1:]:
            if not _SAFE_BATCH_ARG.fullmatch(arg):
                raise UnsafeArgument("refusing to pass an argument containing shell metacharacters or whitespace "
                                     "to a Windows batch launcher")


# --- destination isolation (Phase 1.4.2) -------------------------------------------------------
# Untrusted repository content must not be able to choose the CLI binary or where it sends credentials:
#   * the binary is resolved only from absolute PATH directories (Windows `shutil.which` otherwise searches the
#     current directory first, so a repository could plant `flagsmith.cmd`);
#   * the CLI runs in a fresh empty temporary directory, refused if any ancestor holds a flagsmith.json, so no
#     project config file is reachable from its working directory;
#   * environment variables that name another API host or config file are removed.
CLI_CONFIG_NAME = "flagsmith.json"
ROUTING_ENV = frozenset({"FLAGSMITH_API_URL", "FLAGSMITH_SDK_API_URL", "FLAGSMITH_CONFIG_PATH"})


class IsolationError(UnsafeArgument):
    pass


def resolve_cli(name: str) -> Optional[str]:
    """Absolute path of `name`, searched only in absolute PATH directories, never the current directory."""
    if os.path.dirname(name):  # an explicit path from the caller (not from repository content)
        found = shutil.which(name)
        return os.path.abspath(found) if found else None
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d and os.path.isabs(d):
            found = shutil.which(os.path.join(d, name))  # a directory part: which() searches only that directory
            if found:
                return os.path.abspath(found)
    return None


def isolated_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper() not in ROUTING_ENV}


def check_isolated_cwd(cwd: str) -> None:
    cur = os.path.abspath(cwd)
    while True:
        if os.path.lexists(os.path.join(cur, CLI_CONFIG_NAME)):
            raise IsolationError(f"refusing to run the flagsmith CLI: {CLI_CONFIG_NAME} exists in {cur}, an ancestor "
                                 "of its isolated working directory, and could redirect authenticated requests")
        parent = os.path.dirname(cur)
        if parent == cur:
            return
        cur = parent


def _canon(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _within(child: str, parent: str) -> bool:
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:  # different drives
        return False


def check_executable(path: str, forbidden_roots: Iterable[str] = (), allow_batch: bool = True) -> None:
    """Fail closed before the CLI runs (corrective patch): an absolute path is not automatically trusted.
    Refuses an executable that is directly in the current working directory, inside any forbidden root (the audited
    repository) after resolving links, or, when allow_batch is False, a .cmd/.bat launcher: on Windows a timeout
    kills only the launcher, and subprocess.run then waits without a timeout for pipes held by its children."""
    real, cwd = _canon(path), _canon(os.getcwd())
    if os.path.dirname(real) == cwd or os.path.dirname(_canon(os.path.abspath(path))) == cwd:
        raise IsolationError(f"refusing to run the flagsmith CLI from the current working directory ({path})")
    for root in forbidden_roots:
        if _within(real, _canon(root)) or _within(_canon(os.path.abspath(path)), _canon(root)):
            raise IsolationError(f"refusing to run the flagsmith CLI from inside the audited repository ({path})")
    if not allow_batch and real.lower().endswith(BATCH_SUFFIXES):
        raise IsolationError(f"refusing the batch launcher {path} for live requests: its process tree cannot be "
                             "stopped reliably on timeout; install the native flagsmith executable")


def make_runner(forbidden_roots: Iterable[object] = (), allow_batch: bool = True) -> Runner:
    """A runner like default_runner that also applies check_executable with these roots and launcher policy."""
    roots = tuple(str(r) for r in forbidden_roots)

    def runner(argv: list[str], stdin: Optional[str]) -> "subprocess.CompletedProcess[str]":
        return _run_isolated(argv, stdin, roots, allow_batch)
    return runner


def default_runner(argv: list[str], stdin: Optional[str]) -> "subprocess.CompletedProcess[str]":
    """Run the CLI by its resolved path (argument list, no shell, isolated cwd and env); decode output as UTF-8."""
    return _run_isolated(argv, stdin, (), True)


def _run_isolated(argv: list[str], stdin: Optional[str], forbidden_roots: tuple[str, ...],
                  allow_batch: bool) -> "subprocess.CompletedProcess[str]":
    resolved = resolve_cli(argv[0])
    if resolved is None:
        raise FileNotFoundError(argv[0])
    check_executable(resolved, forbidden_roots, allow_batch)
    full = [resolved, *argv[1:]]
    check_batch_args(full)
    with tempfile.TemporaryDirectory(prefix="referee-cli-", ignore_cleanup_errors=True) as cwd:
        check_isolated_cwd(cwd)
        p = subprocess.run(full, input=stdin.encode("utf-8") if stdin is not None else None,
                           capture_output=True, timeout=TIMEOUT_SECONDS, shell=False, cwd=cwd, env=isolated_env())
    return subprocess.CompletedProcess(full, p.returncode, decode_output(p.stdout), decode_output(p.stderr))


@dataclass
class AdapterStatus:
    ok: bool
    detail: str
    # ok | not_found | timeout | unsafe_argument | isolation | os_error | auth | error | skipped
    kind: str = "ok"


_AUTH_HINT = re.compile(r"(?i)\b(not logged in|log ?in|unauthori[sz]ed|forbidden|401|403|credentials?|authenticat\w*)\b")


class NormalizedResults(BaseModel):
    raw: Any
    top_level_keys: list[str] = Field(default_factory=list)
    decision: Optional[FlagsmithDecision] = None
    notes: list[str] = Field(default_factory=list)


def normalize_results(raw: Any, known_secrets: Iterable[str] = ()) -> NormalizedResults:
    """Schema-agnostic: keep everything, claim nothing. Wire a verified field mapping in here."""
    clean = sanitize(raw, known_secrets)
    keys = sorted(clean.keys()) if isinstance(clean, dict) else []
    return NormalizedResults(raw=clean, top_level_keys=keys, decision=None,
                             notes=["Results schema unverified: no decision extracted. "
                                    "Inspect `raw`, then add a field mapping."])


_ENV_KEY_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")
_EXPERIMENT_ID_RE = re.compile(r"^[0-9]{1,18}$")


class FlagsmithAdapter:
    def __init__(self, runner: Optional[Runner] = None, binary: str = "flagsmith") -> None:
        self.run = runner or default_runner
        self.real = runner is None  # True: this adapter would run the real CLI (see cli.cmd_adapter)
        self.bin = binary

    def _run(self, args: list[str], stdin: Optional[str] = None,
             known_secrets: Iterable[str] = ()) -> tuple[AdapterStatus, str]:
        """Returns (sanitized status, raw stdout). Raw stdout is for parsing only, never for display."""
        known = tuple(known_secrets)
        try:
            p = self.run([self.bin, *args], stdin)
        except FileNotFoundError:
            return AdapterStatus(False, "flagsmith CLI not found on PATH", "not_found"), ""
        except subprocess.TimeoutExpired:
            return AdapterStatus(False, f"flagsmith CLI timed out after {TIMEOUT_SECONDS}s", "timeout"), ""
        except IsolationError as exc:
            return AdapterStatus(False, sanitize_text(str(exc), known), "isolation"), ""
        except UnsafeArgument as exc:
            return AdapterStatus(False, str(exc), "unsafe_argument"), ""
        except OSError as exc:  # permission denied, bad executable format, ...
            return AdapterStatus(False, sanitize_text(f"could not run flagsmith CLI: {exc.strerror or exc}", known),
                                 "os_error"), ""
        if p.returncode == 0:
            return AdapterStatus(True, sanitize_text(p.stdout or "", known).strip(), "ok"), p.stdout or ""
        text = sanitize_text(p.stderr or p.stdout or "", known).strip()
        detail = text or f"flagsmith CLI exited with status {p.returncode}"
        return AdapterStatus(False, detail, "error"), ""

    def _exec(self, args: list[str], stdin: Optional[str] = None) -> AdapterStatus:
        return self._run(args, stdin)[0]

    def check_cli(self) -> AdapterStatus:
        return self._exec(["--version"])

    def validate_auth(self) -> AdapterStatus:
        """Authentication is considered valid if an authenticated read (`project list`) succeeds.
        Executable problems (missing, timeout, ...) keep their own kind; only a CLI that ran and
        refused is classified as an authentication failure."""
        st = self._exec(["project", "list"])
        if not st.ok and st.kind == "error":
            st.kind = "auth" if _AUTH_HINT.search(st.detail) else "error"
        return st

    def get_results(self, environment_key: str, experiment_id: int | str) -> NormalizedResults:
        env, exp = str(environment_key), str(experiment_id)
        if not _ENV_KEY_RE.fullmatch(env):
            raise ValueError("environment key has an unexpected format")
        if not _EXPERIMENT_ID_RE.fullmatch(exp):
            raise ValueError("experiment id must be numeric")
        path = f"api/v1/environments/{env}/experiments/{exp}/results/"
        st, raw_out = self._run(["api", path], known_secrets=[env])
        if not st.ok:
            raise RuntimeError(f"Flagsmith results request failed ({st.kind}): {st.detail}")
        try:
            raw: Any = json.loads(raw_out)
        except json.JSONDecodeError:
            raw = raw_out
        return normalize_results(raw, known_secrets=[env])
