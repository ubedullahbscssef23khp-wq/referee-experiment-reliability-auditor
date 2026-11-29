"""Phase 1.4.2 corrective patch: scanner line numbering and RF005 declaration lookup must stay linear.

Primary evidence is deterministic (characters examined by str.count/str.find, equivalence with the previous
implementations); wall-clock checks are generous and secondary."""
import random
import re
import time
from pathlib import Path
from typing import Optional

import pytest

import referee.scanner as scanner_mod
from referee.models import Status
from referee.scanner import CALL_SCAN_SLACK, RANDOM_RE, Source, _decl_is_random, find_calls, scan, split_args


# --- reference implementations (the pre-patch code, kept verbatim as oracles) ---------------------------------
def old_line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def old_decl_is_random(src: Source, name: str, before_line: int) -> Optional[int]:
    for i in range(min(before_line, len(src.lines)) - 1, -1, -1):
        m = re.match(rf"\s*(?:const|let|var)\s+{re.escape(name)}\s*=\s*(.*)", src.lines[i])
        if m:
            return i + 1 if RANDOM_RE.search(m.group(1)) else None
    return None


class CountingStr(str):
    """Tallies an upper bound of the characters examined by count() and find()."""
    scanned = 0

    def count(self, sub, start=0, end=None):
        end = len(self) if end is None else end
        CountingStr.scanned += max(0, end - start)
        return super().count(sub, start, end)

    def find(self, sub, start=0, end=None):
        end = len(self) if end is None else end
        r = super().find(sub, start, end)
        CountingStr.scanned += (r - start + len(sub)) if r != -1 else max(0, end - start)
        return r


# --- exact line numbers ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    pytest.param("", id="empty"),
    pytest.param("x", id="single-line-no-newline"),
    pytest.param("\n", id="only-newline"),
    pytest.param("a\nb\nc", id="lf-no-trailing"),
    pytest.param("a\nb\nc\n", id="lf-trailing"),
    pytest.param("a\r\nb\r\nc\r\n", id="crlf"),
    pytest.param("a\r\n\r\nb\n\nc", id="mixed-blank-lines"),
    pytest.param("a\rb\nc", id="lone-cr-kept-as-before"),
])
def test_line_of_matches_previous_definition_at_every_offset(text):
    src = Source("a.js", text)
    assert [src.line_of(o) for o in range(len(text) + 1)] == [old_line_of(text, o) for o in range(len(text) + 1)]


def test_line_of_matches_previous_definition_on_random_text():
    rng = random.Random(1402)
    for _ in range(50):
        text = "".join(rng.choice(["a", " ", "\n", "\r\n", "(", "'"]) for _ in range(rng.randint(0, 400)))
        src = Source("a.js", text)
        offsets = [rng.randint(0, len(text)) for _ in range(40)]
        assert [src.line_of(o) for o in offsets] == [old_line_of(text, o) for o in offsets]


def test_call_lines_first_last_and_multiline():
    text = ("getExperimentFlag('first');\n"
            "x();\r\n"
            "getExperimentFlag(\n  'multi',\n  id\n);\n"
            "getExperimentFlag('last')")
    calls = find_calls(Source("a.js", text), "getExperimentFlag")
    assert [(c.line, c.args[0]) for c in calls] == [(1, "'first'"), (3, "'multi'"), (7, "'last'")]


# --- deterministic operation counts --------------------------------------------------------------------------------
@pytest.mark.parametrize("n_calls", [3_000, 30_000])
def test_find_calls_examines_each_character_a_bounded_number_of_times(n_calls):
    text = CountingStr("flagsmith.getExperimentFlag('x');\n" * n_calls)
    CountingStr.scanned = 0
    calls = find_calls(Source("a.js", text), "getExperimentFlag")
    assert len(calls) == n_calls and calls[-1].line == n_calls
    # one newline index for the whole file; the previous code counted from offset 0 for every call
    # (about n_calls * len(text) / 2 characters: 1.5e10 for 30,000 calls)
    assert CountingStr.scanned <= 2 * len(text), CountingStr.scanned


def test_previous_line_counting_was_quadratic_by_the_same_measure():
    text = CountingStr("flagsmith.getExperimentFlag('x');\n" * 3_000)
    CountingStr.scanned = 0
    for m in re.finditer(r"getExperimentFlag\(", text):
        old_line_of(text, m.start())
    assert CountingStr.scanned > 1_000 * len(text)  # the measure detects the old behaviour


# --- split_args: same results as before; argument scanning bounded per pass ---------------------------------------
def old_split_args(text: str, start: int):
    args, depth, cur, i, quote = [], 0, [], start, None
    while i < len(text):
        ch = text[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and i + 1 < len(text):
                cur.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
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


def test_split_args_matches_previous_implementation():
    rng = random.Random(1402)
    alphabet = ["a", "b", " ", ",", "(", ")", "[", "]", "{", "}", "'", '"', "`", "\\", "\n", "x y", "\\'"]
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
        start = rng.randint(0, len(text))
        assert split_args(text, start) == old_split_args(text, start), (text, start)


def _count_split_args(monkeypatch):
    seen = []
    real = scanner_mod.split_args

    def counting(text, start, limit=None):
        args, stop = real(text, start, limit)
        seen.append(stop - start)
        return args, stop
    monkeypatch.setattr(scanner_mod, "split_args", counting)
    return seen


@pytest.mark.parametrize("text", [
    pytest.param("getExperimentFlag(" * 2_000, id="2k-unclosed-36KB"),
    pytest.param("getExperimentFlag(" * 55_000, id="55k-unclosed-990KB"),
    pytest.param("getExperimentFlag('x');\n" * 30_000, id="30k-closed"),
])
def test_argument_scanning_is_bounded_per_pass(monkeypatch, text):
    seen = _count_split_args(monkeypatch)
    src = Source("a.js", text)
    calls = find_calls(src, "getExperimentFlag")
    assert sum(seen) <= len(text) + CALL_SCAN_SLACK  # deterministic: characters scanned for arguments
    closed = text.endswith(";\n")
    assert src.incomplete is (not closed) and (len(calls) == 30_000 if closed else len(calls) < len(seen) + 1)


def test_unclosed_calls_give_an_explicit_unknown_not_a_hang(tmp_path):
    (tmp_path / "a.js").write_text("flagsmith.getExperimentFlag(" * 35_000, encoding="utf-8")  # 980 KB
    t = time.perf_counter()
    rep = scan(tmp_path, ["checkout_completed"])
    assert time.perf_counter() - t < 10.0  # previously: 16.5 s for only 2,000 such calls (36 KB)
    inc = [x for x in rep.findings if x.title == "Analysis incomplete"]
    assert len(inc) == 1 and inc[0].status == Status.UNKNOWN and inc[0].file == "a.js"


def test_single_unclosed_call_at_end_of_file_is_unchanged():
    src = Source("a.js", "x();\ngetExperimentFlag('x'")
    calls = find_calls(src, "getExperimentFlag")
    assert [(c.line, c.args) for c in calls] == [(2, [])] and not src.incomplete  # same as before the patch


# --- RF005 declaration lookup: same answers as before, without a backward walk per call -------------------------
def test_decl_lookup_matches_previous_implementation():
    rng = random.Random(7)
    names = ["u", "id", "uid", "u2", "$u"]
    rhs = ["uuid()", "crypto.randomUUID()", "user.id", "'fixed'", "Math.random()", "nanoid()"]
    for _ in range(200):
        lines = []
        for _ in range(rng.randint(0, 30)):
            kind = rng.random()
            name = rng.choice(names)
            if kind < 0.4:
                lines.append(f"{rng.choice(['', '  ', '\t'])}{rng.choice(['const', 'let', 'var'])} {name} = {rng.choice(rhs)};")
            elif kind < 0.5:
                lines.append(f"const {name}{rng.choice(['x', '$', ''])}= {rng.choice(rhs)}")
            elif kind < 0.6:
                lines.append(f"let a = 1; const {name} = uuid();")
            else:
                lines.append(f"identify({name});")
        src = Source("a.js", rng.choice(["\n", "\r\n"]).join(lines))
        for name in names:
            for before in range(0, len(lines) + 3):
                assert _decl_is_random(src, name, before) == old_decl_is_random(src, name, before), (lines, name, before)


# --- whole-scan regressions on large files (secondary, generous wall-clock bounds) -------------------------------
BUNDLE_CHUNK = ('function c(e){return e.init({environmentID:"k",enableEvents:!0}),e.identify(e.u),'
                'e.getExperimentFlag("checkout_button_copy")}var d=function(t){return t.trackEvent("checkout_completed"),'
                't.flushEvents()},q=[1,2,3].map(function(n){return n*2});')


@pytest.mark.parametrize("text", [
    pytest.param("flagsmith.getExperimentFlag('x');" * 30_000, id="30k-experiment-calls-review-input"),
    pytest.param("getExperimentFlag('x');\n" * 30_000, id="30k-experiment-calls-one-per-line"),
    pytest.param("const u = getUser();\n" + "flagsmith.identify(u);\n" * 40_000, id="40k-identify-calls"),
    pytest.param("flagsmith.trackEvent('checkout_completed');\n" * 22_000, id="22k-track-calls"),
    pytest.param(BUNDLE_CHUNK * (990_000 // len(BUNDLE_CHUNK)), id="minified-bundle-one-line"),
    pytest.param((BUNDLE_CHUNK + "\n") * (990_000 // (len(BUNDLE_CHUNK) + 1)), id="bundle-many-lines"),
])
def test_full_scan_of_large_files_is_bounded(tmp_path, text):
    assert len(text.encode("utf-8")) < 1_000_000  # under the read limit, so the file really is scanned
    (tmp_path / "bundle.js").write_text(text, encoding="utf-8")
    t = time.perf_counter()
    rep = scan(tmp_path, ["checkout_completed"])
    elapsed = time.perf_counter() - t
    assert rep.files_scanned == 1 and not any(x.rule_id == "RF000" for x in rep.findings)
    assert elapsed < 10.0, elapsed  # the review measured > 20 s for the first case before the patch
    assert all(x.status in Status for x in rep.findings)
