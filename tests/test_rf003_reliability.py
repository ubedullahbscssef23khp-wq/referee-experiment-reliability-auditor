"""Phase 2.2 regression tests for the Phase 2.1 RF003 audit findings D1–D5.

D1  no super-linear time on minified lines with repeated mismatches; exact patch targeting kept
D2  a trackEvent the finder cannot parse never yields "Metric event never tracked" FAIL
D3  reassigned / shadowed / re-declared / parameter receivers are not established: no FAIL, no patch
D5  the shared literal() keeps LF001 conservative (concatenated / escaped / dynamic names are UNKNOWN)"""
import time
from pathlib import Path

import pytest

from referee.live import audit, retrieve
from referee.patches import build_patches
from referee.scanner import scan
from referee.snapshot import SnapshotClient
from referee.verdict import build_verdict

M = ["checkout_completed"]
IMPORT = "import flagsmith from '@flagsmith/flagsmith';\n"
BAD = "flagsmith.trackEvent('Checkout_Completed');"
NEVER = ("FAIL", "Metric event never tracked")
CASE = ("FAIL", "Event name case mismatch")
DEMO = Path(__file__).parent.parent / "demo"


def run(tmp_path: Path, files: dict, events=M):
    for name, text in files.items():
        # end with a newline: difflib renders a final line without one as "-old+new" on a single diff line
        (tmp_path / name).write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    rep = scan(tmp_path, events)
    rf003 = {(x.status.value, x.title) for x in rep.findings if x.rule_id == "RF003"}
    patches = [p for p in build_patches(rep) if "RF003" in p.rule_ids]
    return rep, rf003, build_verdict(rep).verdict.value, patches


def changed(p):
    return [ln for ln in p.diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]


# --- D1: linear time on minified lines --------------------------------------------------------------------------
def _minified(tmp_path: Path, kb: int) -> float:
    d = tmp_path / f"m{kb}"
    d.mkdir()
    (d / "a.js").write_text(IMPORT + BAD * (kb * 1000 // len(BAD)), encoding="utf-8")
    t0 = time.perf_counter()
    rep = scan(d, M)
    dt = time.perf_counter() - t0
    assert any(x.title == "Event name case mismatch" for x in rep.findings)
    assert not any(x.title == "Path not read" for x in rep.findings)   # really scanned, not skipped
    return dt


def test_minified_line_with_repeated_mismatches_scales_linearly(tmp_path):
    """Phase 2.1 D1: 240 KB took 25 s and 480 KB over 150 s (each mismatch re-scanned the whole line)."""
    t120, t480 = _minified(tmp_path, 120), _minified(tmp_path, 480)
    # 4x the input: linear is about 4x, quadratic about 16x. Bounded ratio plus a generous absolute ceiling.
    assert t480 < 60, t480
    assert t480 / max(t120, 0.05) < 8, (t120, t480)


@pytest.mark.parametrize("kb", [240, 480])
def test_minified_repeated_mismatch_is_bounded_deterministic_and_not_patched(tmp_path, kb):
    d = tmp_path / "app"
    d.mkdir()
    (d / "a.js").write_text(IMPORT + BAD * (kb * 1000 // len(BAD)), encoding="utf-8")
    a, b = scan(d, M), scan(d, M)
    assert a.model_dump(exclude={"root"}) == b.model_dump(exclude={"root"})
    mism = [x for x in a.findings if x.title == "Event name case mismatch"]
    assert 0 < len(mism) <= 200 and not any(x.fixable for x in mism)  # many identical literals on one line: no fix
    assert len(a.model_dump_json()) < 1_000_000


def test_distinct_names_on_one_line_each_patched_exactly(tmp_path):
    rep, rf003, v, patches = run(tmp_path, {"a.js": IMPORT + "flagsmith.trackEvent('Checkout_Completed'); "
                                            "flagsmith.trackEvent('Signup_Done');"}, ["checkout_completed", "signup_done"])
    assert rf003 == {CASE} and v == "INVALID"
    assert changed(patches[0]) == ["-flagsmith.trackEvent('Checkout_Completed'); flagsmith.trackEvent('Signup_Done');",
                                   "+flagsmith.trackEvent('checkout_completed'); flagsmith.trackEvent('signup_done');"]


@pytest.mark.parametrize("line", [
    pytest.param(BAD + " " + BAD, id="duplicate-literal"),
    pytest.param(BAD + " // was 'Checkout_Completed'", id="literal-also-in-comment"),
    pytest.param("const label = 'Checkout_Completed'; " + BAD, id="literal-also-in-string"),
])
def test_non_unique_literal_on_the_line_is_never_patched(tmp_path, line):
    rep, rf003, v, patches = run(tmp_path, {"a.js": IMPORT + line})
    assert CASE in rf003 and v == "INVALID" and patches == []


# --- D2: missed or unparsed calls never prove a metric event is absent ----------------------------------------------
OTHER = IMPORT + "flagsmith.trackEvent('page_view');\n"


@pytest.mark.parametrize("code,parsed", [
    pytest.param("flagsmith.trackEvent?.('checkout_completed');", True, id="optional-call"),
    pytest.param("flagsmith.trackEvent<Record<string, number>>('checkout_completed');", True, id="nested-generic"),
    pytest.param("const { trackEvent } = flagsmith;\nfunction d() { return trackEvent('checkout_completed'); }", True, id="bare-after-return"),
    pytest.param("const { trackEvent } = flagsmith;\nasync function d() { await trackEvent('checkout_completed'); }", True, id="bare-after-await"),
    pytest.param("flagsmith.trackEvent<\n  string\n>('checkout_completed');", True, id="multi-line-generic"),
    pytest.param("flagsmith.trackEvent<A<B<C>>>('checkout_completed');", False, id="generic-too-deep"),
    pytest.param("const t = flagsmith.trackEvent;\nt('checkout_completed');", False, id="method-reference"),
    pytest.param("if (typeof flagsmith.trackEvent === 'function') { go(); }", False, id="typeof-check"),
])
def test_missed_call_next_to_a_confirmed_call_is_not_a_never_tracked_fail(tmp_path, code, parsed):
    rep, rf003, v, patches = run(tmp_path, {"a.js": OTHER + code})
    assert NEVER not in rf003 and v != "INVALID" and patches == []
    if parsed:  # the call is now recognised and matches the metric
        assert ("FAIL", "Event name case mismatch") not in rf003
    else:       # not a supported call shape: reported, and the metric stays UNKNOWN
        assert ("UNKNOWN", "trackEvent usage not parsed") in rf003 and ("UNKNOWN", "Metric event not established") in rf003


def test_recognised_optional_call_still_reports_a_real_mismatch(tmp_path):
    rep, rf003, v, patches = run(tmp_path, {"a.js": IMPORT + "flagsmith.trackEvent?.('Checkout_Completed');"})
    assert rf003 == {CASE} and v == "INVALID"
    assert changed(patches[0]) == ["-flagsmith.trackEvent?.('Checkout_Completed');", "+flagsmith.trackEvent?.('checkout_completed');"]


def test_unparsed_usage_does_not_hide_an_independent_confirmed_mismatch(tmp_path):
    rep, rf003, v, patches = run(tmp_path, {"a.js": IMPORT + "const t = flagsmith.trackEvent;\n" + BAD})
    assert CASE in rf003 and v == "INVALID" and len(patches) == 1


@pytest.mark.parametrize("code", [
    pytest.param("const x = 1\ntrackEvent('checkout_completed')", id="statement-after-asi"),
    pytest.param("foo(trackEvent('checkout_completed'))", id="argument"),
    pytest.param("x = trackEvent('checkout_completed')", id="assignment-rhs"),
])
def test_bare_calls_in_expression_context_are_seen(tmp_path, code):
    rep, rf003, v, _ = run(tmp_path, {"a.js": OTHER + code})
    assert NEVER not in rf003 and ("UNKNOWN", "Event receiver not established") in rf003


@pytest.mark.parametrize("code", [
    pytest.param("// the metric counts 'checkout_completed' (lower case).\n" + BAD, id="comment-ending-in-dot-before-call"),
    pytest.param("/* note. */ " + BAD, id="block-comment-before-call"),
    pytest.param("flagsmith // the SDK\n  .trackEvent('Checkout_Completed');", id="comment-inside-chain"),
    pytest.param("// see docs.\ntrackEvent2();\n" + BAD, id="comment-then-other-code"),
])
def test_comments_never_feed_the_receiver_lookback(tmp_path, code):
    """Phase 2.2 regression: a '.' inside a preceding comment was read as a member-chain dot (the demo's own call)."""
    rep, rf003, v, patches = run(tmp_path, {"a.js": IMPORT + code})
    assert CASE in rf003 and ("UNKNOWN", "trackEvent usage not parsed") not in rf003 and v == "INVALID"


def test_declarations_are_not_calls_or_unparsed_usages(tmp_path):
    code = (IMPORT + "function trackEvent(n) { return n; }\nfunction* trackEvent2() {}\nclass A { trackEvent(n) { return n; } }\n"
            "flagsmith.trackEvent('checkout_completed');\n")
    rep, rf003, v, _ = run(tmp_path, {"a.js": code})
    assert rf003 == {("PASS", "Event/metric match")}


# --- D3: receivers whose identity is not established -----------------------------------------------------------------
MIX = "import mixpanel from 'mixpanel-browser';\n"
NOT_EST = {("UNKNOWN", "Event receiver not established"), ("UNKNOWN", "Metric event not established")}


@pytest.mark.parametrize("code", [
    pytest.param(IMPORT + MIX + "let fs = flagsmith;\nfs = mixpanel;\nfs.trackEvent('Checkout_Completed');", id="B09-reassigned"),
    pytest.param(IMPORT + MIX + "function f() {\n  const flagsmith = mixpanel;\n  flagsmith.trackEvent('Checkout_Completed');\n}", id="B10-shadowed"),
    pytest.param("function track(flagsmith) {\n  flagsmith.trackEvent('Checkout_Completed');\n}", id="function-parameter"),
    pytest.param("const track = (flagsmith) => flagsmith.trackEvent('Checkout_Completed');", id="arrow-parameter"),
    pytest.param("const track = flagsmith => flagsmith.trackEvent('Checkout_Completed');", id="arrow-single-parameter"),
    pytest.param("class A {\n  track(flagsmith) {\n    flagsmith.trackEvent('Checkout_Completed');\n  }\n}", id="method-parameter"),
    pytest.param(IMPORT + MIX + "const a = flagsmith;\nlet b = a;\nb = mixpanel;\nb.trackEvent('Checkout_Completed');", id="alias-chain-then-reassigned"),
    pytest.param(IMPORT + "let flagsmith2 = flagsmith;\nflagsmith2 = getClient();\nflagsmith2.trackEvent('Checkout_Completed');", id="reassigned-to-unknown"),
])
def test_unestablished_receivers_are_unknown_never_fail_or_patch(tmp_path, code):
    rep, rf003, v, patches = run(tmp_path, {"a.js": code})
    assert rf003 == NOT_EST and v == "KEEP RUNNING" and patches == []


@pytest.mark.parametrize("code,file_", [
    pytest.param(IMPORT + "import { createFlagsmithInstance } from 'flagsmith';\nconst b = createFlagsmithInstance();\n"
                 "flagsmith.trackEvent('checkout_completed');\nb.trackEvent('Checkout_Completed');", "a.js", id="two-sdk-instances"),
    pytest.param("import { useFlagsmith } from 'flagsmith/react';\nfunction A() { const fs = useFlagsmith(); fs.trackEvent('x'); }\n"
                 "function B() { const fs = useFlagsmith(); fs.trackEvent('Checkout_Completed'); }", "a.js", id="same-name-sdk-twice"),
    pytest.param(IMPORT + "if (flagsmith) {\n  flagsmith.trackEvent('Checkout_Completed');\n}", "a.js", id="if-on-sdk-is-not-a-parameter"),
    pytest.param(IMPORT + "const fs = flagsmith;\nfs.trackEvent('Checkout_Completed');", "a.js", id="plain-alias"),
])
def test_established_flagsmith_mismatches_are_still_found_and_patched_exactly(tmp_path, code, file_):
    rep, rf003, v, patches = run(tmp_path, {file_: code})
    assert CASE in rf003 and v == "INVALID" and len(patches) == 1
    minus = [ln for ln in changed(patches[0]) if ln.startswith("-")]
    assert len(minus) == 1 and "'Checkout_Completed'" in minus[0]
    assert [ln.replace("'checkout_completed'", "'Checkout_Completed'") for ln in changed(patches[0]) if ln.startswith("+")] \
        == [m.replace("-", "+", 1) for m in minus]


def test_third_party_analytics_is_ignored_not_patched(tmp_path):
    code = IMPORT + MIX + "import amp from '@amplitude/analytics-browser';\nmixpanel.trackEvent('Checkout_Completed');\n" \
                          "amp.trackEvent('Checkout_Completed');\nflagsmith.trackEvent('checkout_completed');"
    rep, rf003, v, patches = run(tmp_path, {"a.js": code})
    assert rf003 == {("PASS", "Event/metric match")} and patches == []


# --- D5: LF001 through the shared literal() -------------------------------------------------------------------------
def _lf001(tmp_path: Path, flag_arg: str):
    app = tmp_path / "app"
    app.mkdir()
    (app / "a.js").write_text(IMPORT + "await flagsmith.identify(u.id);\n"
                              f"const cta = await flagsmith.getExperimentFlag({flag_arg});\n", encoding="utf-8")
    client = SnapshotClient(DEMO / "flagsmith-snapshot")
    cfg = retrieve(client, 1001, 2001, SnapshotClient.ENV_TOKEN)
    report, _ = audit(cfg, app)
    return sorted(it.finding.status.value for it in report.items if it.finding.rule_id == "LF001")


@pytest.mark.parametrize("flag_arg,want", [
    pytest.param("'checkout_cta_copy'", ["PASS"], id="literal-match"),
    pytest.param("'checkout_cta'", ["FAIL"], id="literal-mismatch"),
    pytest.param("'checkout_' + 'cta_copy'", ["UNKNOWN"], id="concatenated"),
    pytest.param(r"'checkout\_cta_copy'", ["UNKNOWN"], id="escaped"),
    pytest.param("flagName", ["UNKNOWN"], id="variable"),
    pytest.param("`checkout_${x}`", ["UNKNOWN"], id="template-interpolation"),
])
def test_lf001_flag_name_parsing_is_conservative(tmp_path, flag_arg, want):
    assert _lf001(tmp_path, flag_arg) == want
