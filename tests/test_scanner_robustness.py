"""Phase 1.4.3: defects found by adversarial measurement of the full scan.

1. Evidence snippets were the whole source line: on a minified (single-line) file every finding copied the entire
   file, so memory grew with findings x line length (847 million characters for a 120 KB file; MemoryError with a
   7 GB peak at 960 KB).
2. Hostile JSON (deep nesting, over-long integers, wrong top-level type) in package.json, package-lock.json or an
   installed package's package.json raised RecursionError / ValueError / AttributeError out of scan()."""
import re
import time
import tracemalloc
from pathlib import Path

import pytest

from referee.models import Status
from referee.scanner import MAX_EVIDENCE_CHARS, Source, scan

FLAG = "flagsmith.getExperimentFlag('checkout_button_copy');\n"


def _write(d: Path, files: dict) -> Path:
    for rel, text in files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))  # exact bytes: no newline translation, so sizes are what they say
    return d


# --- 1. bounded evidence --------------------------------------------------------------------------------------------
def test_evidence_of_a_long_line_is_bounded_and_marked():
    long_line = "x = 1; " * 10_000 + "trackEvent('e');"
    src = Source("a.js", "first\n" + long_line + "\nlast")
    snip = src.snippet(2)
    assert len(snip) <= MAX_EVIDENCE_CHARS + 60 and snip.startswith("x = 1;") and "more characters" in snip
    assert src.snippet(1) == "first" and src.snippet(3) == "last"  # short lines are unchanged


def test_many_findings_on_one_minified_line_stay_small(tmp_path):
    # the measured case: unterminated comment, one line. RF003 review (G3): a bare trackEvent('x') is no longer a
    # Flagsmith call, so the flood uses the SDK receiver (same bytes per finding order of magnitude)
    text = FLAG + "/* " + "flagsmith.trackEvent('x'); " * (480_000 // 17)  # same call count as before (~760 KB)
    _write(tmp_path, {"a.js": text})
    # time and memory are measured in separate scans (Phase 1.5): tracemalloc roughly triples the runtime, so a
    # wall-clock bound measured under it failed on a loaded machine (23 s) although the scan itself takes 2-8 s
    t = time.perf_counter()
    rep = scan(tmp_path, ["checkout_completed"])
    elapsed = time.perf_counter() - t
    tracemalloc.start()
    scan(tmp_path, ["checkout_completed"])
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    # precondition: a real flood. Since Phase 1.6 it is summarised (see test_flood_memory_and_output_...): the summary
    # states how many findings beyond the listed ones exist
    flood = [x for x in rep.findings if "more not listed" in x.title]
    assert flood and int(re.search(r"\((\d+) more not listed\)", flood[0].title).group(1)) > 20_000
    total = sum(len(x.evidence or "") for x in rep.findings)
    assert total <= len(rep.findings) * (MAX_EVIDENCE_CHARS + 60)     # deterministic: bounded per finding
    assert all(x.line in (1, 2) for x in rep.findings if x.evidence)  # line numbers stay exact
    assert peak < 400e6 and elapsed < 20, (peak, elapsed)             # before: 24.9 s here, MemoryError at 960 KB
    assert any(x.title == "Lexical analysis ambiguous" and x.status == Status.UNKNOWN for x in rep.findings)


# --- 3. evidence from a lexically ambiguous span never yields PASS --------------------------------------------------
JSX_TAIL = ("await flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');\nconst el = <p>Don't</p>;\n"
            "flagsmith.trackEvent('checkout_completed');\nawait flagsmith.flushEvents();\n")


def _passes(rep, rules=("RF003", "RF004", "RF005", "RF006")):
    return {(x.rule_id, x.title) for x in rep.findings if x.rule_id in rules and x.status == Status.PASS}


def test_pass_resting_on_the_ambiguous_tail_becomes_unknown(tmp_path):
    rep = scan(_write(tmp_path, {"a.jsx": JSX_TAIL}), ["checkout_completed"])
    assert ("RF003", "Event/metric match") not in _passes(rep) and ("RF006", "Events flushed") not in _passes(rep)
    downgraded = [x for x in rep.findings if x.rule_id in ("RF003", "RF006") and x.status == Status.UNKNOWN
                  and "lexically ambiguous" in x.explanation]
    assert {x.title for x in downgraded} >= {"Events flushed"}
    # RF003 review (G4): a trackEvent in ambiguous/JSX code is UNKNOWN at the source, so no RF003 PASS is ever formed
    # (previously a PASS was formed and then downgraded); it is never a PASS and offers no patch
    rf003 = [x for x in rep.findings if x.rule_id == "RF003"]
    assert {x.status for x in rf003} == {Status.UNKNOWN} and not any(x.fixable for x in rf003)
    assert {x.title for x in rf003} >= {"Event call in ambiguous code", "Metric event not established"}
    # Phase 1.6 (P16-F1): this is a JSX file, whose text between tags is lexed as code, so even the PASS before the
    # ambiguity line (identify on line 1, flag on line 2) is not trusted. The non-JSX branch, where a PASS before the
    # ambiguity line IS kept, is covered by test_jsx_conservative.test_non_jsx_ambiguity_keeps_passes_before_...
    assert ("RF004", "Identify before experiment flag") not in _passes(rep)
    assert any(x.rule_id == "RF004" and x.status == Status.UNKNOWN for x in rep.findings)


def test_the_same_code_without_ambiguity_keeps_its_passes(tmp_path):
    # plain JS, no JSX: a JSX closing tag such as </p> is itself lexically ambiguous (documented limitation)
    rep = scan(_write(tmp_path, {"a.js": JSX_TAIL.replace("const el = <p>Don't</p>;", 'const el = "Do not";')}),
               ["checkout_completed"])
    assert {("RF003", "Event/metric match"), ("RF006", "Events flushed")} <= _passes(rep)
    assert not any("lexically ambiguous" in x.explanation for x in rep.findings)


# --- 4. P15-05: auto-fix patches edit the line the finding is about -------------------------------------------------
from referee.patches import build_patches  # noqa: E402

RF006_SCRIPT = ("import flagsmith from '@flagsmith/flagsmith';\n{extra}\nasync function main() {{\n"
                "  await flagsmith.identify('u');\n  flagsmith.getExperimentFlag('f');\n"
                "  flagsmith.trackEvent('checkout_completed');\n  process.exit(0);\n}}\nmain();\n")
ESM = '{"type": "module", "dependencies": {"@flagsmith/flagsmith": "^12.4.0"}}'


def _changed_lines(patch):
    return [ln for ln in patch.diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]


@pytest.mark.parametrize("extra", [pytest.param("// section\x0cbreak", id="form-feed"),
                                   pytest.param("const s = 'a b';", id="unicode-line-separator"),
                                   pytest.param("const s = 'a\x85b';", id="next-line-char")])
def test_rf006_patch_inserts_the_flush_before_the_exit(tmp_path, extra):
    text = RF006_SCRIPT.format(extra=extra)
    rep = scan(_write(tmp_path, {"scripts/sim.js": text, "package.json": ESM}), ["checkout_completed"])
    x = next(f for f in rep.findings if f.rule_id == "RF006" and f.fixable)
    assert text.split("\n")[x.line - 1].strip() == "process.exit(0);"   # the reported line IS the exit line
    [patch] = build_patches(rep)
    new = patch.new_content.split("\n")
    i = next(k for k, ln in enumerate(new) if "flushEvents" in ln)
    assert new[i + 1].strip() == "process.exit(0);"                     # inserted immediately before it


def test_rf002_patch_edits_the_variant_line_not_its_neighbour(tmp_path):
    text = ("#!/bin/sh\n# notes\x0cmore\nflagsmith feature create f --value control --enabled\n"
            "flagsmith feature variant add f --value \"Green\" --weight 0\necho done\n")
    rep = scan(_write(tmp_path, {"setup.sh": text}), [])
    [patch] = build_patches(rep)
    assert _changed_lines(patch) == ['-flagsmith feature variant add f --value "Green" --weight 0',
                                     '+flagsmith feature variant add f --value "Green" --weight 0 --key green']


def test_lone_carriage_returns_get_no_automatic_patch(tmp_path):
    """The scanner reads a lone CR as a line break but the patch editor splits on LF only: no patch is offered
    (the finding is still reported) rather than one that edits a different line."""
    text = "#!/bin/sh\r# notes\rflagsmith feature variant add f --value \"Green\" --weight 0\recho done\r"
    rep = scan(_write(tmp_path, {"setup.sh": text}), [])
    assert any(f.rule_id == "RF002" and f.status == Status.FAIL for f in rep.findings)
    assert build_patches(rep) == []


# --- 5. Phase 1.6 Batch E: bounded finding floods (no finding is dropped from the verdict) -------------------------
from referee.verdict import build_verdict  # noqa: E402

MAX_SIMILAR = getattr(__import__("referee.scanner", fromlist=["x"]), "MAX_SIMILAR_FINDINGS", 200)
WRONG_EVENT = "flagsmith.trackEvent('Checkout_Completed');\n"


def _summaries(rep):
    return [x for x in rep.findings if "more not listed" in x.title]


def test_multi_line_fail_flood_is_summarised_with_the_same_status(tmp_path):
    n = 1_000
    rep = scan(_write(tmp_path, {"a.js": FLAG + WRONG_EVENT * n}), ["checkout_completed"])
    fails = [x for x in rep.findings if x.title == "Event name case mismatch"]
    assert len(fails) == MAX_SIMILAR and [x.line for x in fails] == list(range(2, MAX_SIMILAR + 2))  # first ones kept
    [summary] = [x for x in _summaries(rep) if x.rule_id == "RF003"]
    assert summary.status == Status.FAIL and f"{n - MAX_SIMILAR} further" in summary.explanation
    assert build_verdict(rep).verdict.value == "INVALID"


def test_group_exactly_at_the_limit_is_listed_in_full(tmp_path):
    rep = scan(_write(tmp_path, {"a.js": FLAG + WRONG_EVENT * MAX_SIMILAR}), ["checkout_completed"])
    assert sum(x.title == "Event name case mismatch" for x in rep.findings) == MAX_SIMILAR and not _summaries(rep)


def test_flood_memory_and_output_are_bounded_and_deterministic(tmp_path):
    # Phase 1.5: 56,477 findings, 127 MB, 32.7 MB JSON. RF003 review (G3): the SDK receiver keeps this a real flood
    text = FLAG + "/* " + "flagsmith.trackEvent('x'); " * (960_000 // 27)
    _write(tmp_path, {"a.js": text})
    tracemalloc.start()
    rep = scan(tmp_path, ["checkout_completed"])
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert len(rep.findings) < 3 * MAX_SIMILAR, len(rep.findings)
    assert peak < 40e6, peak                                   # deterministic allocation measure, not wall-clock
    assert len(rep.model_dump_json()) < 1_000_000
    assert rep.model_dump(exclude={"root"}) == scan(tmp_path, ["checkout_completed"]).model_dump(exclude={"root"})
    # RF003 review (G4): calls inside the unterminated comment are ambiguous code, so the summary is UNKNOWN
    unk = [x for x in _summaries(rep) if x.status == Status.UNKNOWN]
    assert unk and all(x.status != Status.PASS for x in _summaries(rep))


# --- 2. hostile JSON never escapes scan() ---------------------------------------------------------------------------
PKG = '{"dependencies": {"@flagsmith/flagsmith": "^12.4.0"}}'


@pytest.mark.parametrize("bad", [
    pytest.param('{"dependencies": ' + "[" * 100_000 + "}", id="deep-nesting"),
    pytest.param('{"version": ' + "9" * 5_000 + "}", id="int-over-digit-limit"),
], )
def test_hostile_package_json_is_unknown_not_a_crash(tmp_path, bad):
    rep = scan(_write(tmp_path, {"package.json": bad, "a.js": FLAG}), [])
    assert any(x.rule_id == "RF000" and x.file == "package.json" and x.status == Status.UNKNOWN for x in rep.findings)


@pytest.mark.parametrize("lock", [
    pytest.param("[]", id="top-level-list"),
    pytest.param('{"packages": ' + "[" * 100_000 + "}", id="deep-nesting"),
    pytest.param('{"lockfileVersion": ' + "9" * 5_000 + "}", id="int-over-digit-limit"),
    pytest.param('{"packages": []}', id="packages-not-an-object"),
])
def test_hostile_package_lock_never_crashes_and_never_verifies(tmp_path, lock):
    rep = scan(_write(tmp_path, {"package.json": PKG, "package-lock.json": lock, "a.js": FLAG}), [])
    rf001 = [x for x in rep.findings if x.rule_id == "RF001"]
    assert rf001 and not any(x.status == Status.PASS and "lock" in x.explanation.lower() for x in rf001)


@pytest.mark.parametrize("installed", [
    pytest.param('{"version": ' + "[" * 100_000 + "}", id="deep-nesting"),
    pytest.param('{"version": ' + "9" * 5_000 + "}", id="int-over-digit-limit"),
])
def test_hostile_installed_package_json_never_crashes(tmp_path, installed):
    rep = scan(_write(tmp_path, {"package.json": PKG, "node_modules/@flagsmith/flagsmith/package.json": installed,
                                 "a.js": FLAG}), [])
    assert any(x.rule_id == "RF001" for x in rep.findings)
