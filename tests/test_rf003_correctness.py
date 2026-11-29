"""RF003 correctness (RF003 review, G1–G6). Each case asserts the exact RF003 (status, title) set, the verdict, and
whether an automatic patch is offered, and for which line. No case may turn uncertainty into PASS, and no unresolved
or non-Flagsmith call may produce a FAIL or a patch."""
from pathlib import Path

import pytest

from referee.models import Status
from referee.patches import build_patches
from referee.scanner import literal, scan
from referee.verdict import build_verdict

M = ["checkout_completed"]
IMPORT = "import flagsmith from '@flagsmith/flagsmith';\n"
HEAD = "await flagsmith.identify(u.id);\nconst f = await flagsmith.getExperimentFlag('checkout_button_copy');\n"
FLUSH = "\nawait flagsmith.flushEvents();\n"


def run(tmp_path: Path, files: dict, events=M):
    for name, text in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    rep = scan(tmp_path, events)
    rf003 = {(x.status.value, x.title) for x in rep.findings if x.rule_id == "RF003"}
    patches = [p for p in build_patches(rep) if "RF003" in p.rule_ids]
    return rep, rf003, build_verdict(rep).verdict.value, patches


def changed(p):
    return [ln for ln in p.diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]


NEVER = ("FAIL", "Metric event never tracked")
NOT_EST = ("UNKNOWN", "Metric event not established")

CASES = [
    # id, files, events, expected RF003 set, verdict, expected patch (file, [-old, +new]) or None
    ("exact-match", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('checkout_completed');" + FLUSH}, M,
     {("PASS", "Event/metric match")}, "KEEP RUNNING", None),
    ("case-only-mismatch", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('Checkout_Completed');" + FLUSH}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID",
     ("a.js", ["-flagsmith.trackEvent('Checkout_Completed');", "+flagsmith.trackEvent('checkout_completed');"])),
    ("different-literal", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('purchase');" + FLUSH}, M,
     {("WARNING", "Event not used by any metric"), NEVER}, "INVALID", None),
    ("no-metric-evidence", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('checkout_completed');" + FLUSH}, [],
     {("UNKNOWN", "Event/metric match")}, "KEEP RUNNING", None),
    ("constant", {"a.js": IMPORT + HEAD + "const EVT = 'checkout_completed';\nflagsmith.trackEvent(EVT);" + FLUSH}, M,
     {("UNKNOWN", "Dynamic event name"), NOT_EST}, "KEEP RUNNING", None),
    ("wrapper-parameter", {"a.js": IMPORT + HEAD + "function track(e) { flagsmith.trackEvent(e); }\ntrack('checkout_completed');" + FLUSH}, M,
     {("UNKNOWN", "Dynamic event name"), NOT_EST}, "KEEP RUNNING", None),
    ("template-interpolation", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent(`${kind}_completed`);" + FLUSH}, M,
     {("UNKNOWN", "Dynamic event name"), NOT_EST}, "KEEP RUNNING", None),
    ("concatenation", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('checkout_' + 'completed');" + FLUSH}, M,
     {("UNKNOWN", "Dynamic event name"), NOT_EST}, "KEEP RUNNING", None),
    ("duplicate-correct", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('checkout_completed');\nflagsmith.trackEvent('checkout_completed');" + FLUSH}, M,
     {("PASS", "Event/metric match")}, "KEEP RUNNING", None),
    ("correct-plus-case-mismatch", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('checkout_completed');\nflagsmith.trackEvent('CHECKOUT_COMPLETED');" + FLUSH}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID",
     ("a.js", ["-flagsmith.trackEvent('CHECKOUT_COMPLETED');", "+flagsmith.trackEvent('checkout_completed');"])),
    ("dynamic-does-not-hide-confirmed-mismatch", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent(name);\nflagsmith.trackEvent('Checkout_Completed');" + FLUSH}, M,
     {("UNKNOWN", "Dynamic event name"), ("FAIL", "Event name case mismatch")}, "INVALID",
     ("a.js", ["-flagsmith.trackEvent('Checkout_Completed');", "+flagsmith.trackEvent('checkout_completed');"])),
    ("mixpanel-imported-plus-correct", {"a.js": IMPORT + "import mixpanel from 'mixpanel-browser';\n" + HEAD
                                        + "mixpanel.trackEvent('Checkout_Completed');\nflagsmith.trackEvent('checkout_completed');" + FLUSH}, M,
     {("PASS", "Event/metric match")}, "KEEP RUNNING", None),
    ("mixpanel-unbound-plus-correct", {"a.js": IMPORT + HEAD + "mixpanel.trackEvent('Checkout_Completed');\nflagsmith.trackEvent('checkout_completed');" + FLUSH}, M,
     {("PASS", "Event/metric match"), ("UNKNOWN", "Event receiver not established")}, "KEEP RUNNING", None),
    ("mixpanel-only", {"a.js": IMPORT + "import mixpanel from 'mixpanel-browser';\n" + HEAD + "mixpanel.trackEvent('Checkout_Completed');" + FLUSH}, M,
     {("WARNING", "Conversion event")}, "KEEP RUNNING", None),
    ("jsx-text-fake-call", {"a.jsx": IMPORT + HEAD + "flagsmith.trackEvent('checkout_completed');" + FLUSH
                            + "export const Help = () => <p>Do not call trackEvent('Checkout_Completed') here</p>;\n"}, M,
     {("UNKNOWN", "Event call in ambiguous code"), NOT_EST}, "KEEP RUNNING", None),
    ("comment-fake-call", {"a.js": IMPORT + HEAD + "// flagsmith.trackEvent('Checkout_Completed');\nflagsmith.trackEvent('checkout_completed');" + FLUSH}, M,
     {("PASS", "Event/metric match")}, "KEEP RUNNING", None),
    ("string-fake-call", {"a.js": IMPORT + HEAD + "const s = \"flagsmith.trackEvent('Checkout_Completed')\";\nflagsmith.trackEvent('checkout_completed');" + FLUSH}, M,
     {("PASS", "Event/metric match")}, "KEEP RUNNING", None),
    ("typescript-generic", {"a.ts": IMPORT + HEAD + "flagsmith.trackEvent<string>('Checkout_Completed');" + FLUSH}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID",
     ("a.ts", ["-flagsmith.trackEvent<string>('Checkout_Completed');", "+flagsmith.trackEvent<string>('checkout_completed');"])),
    ("generic-text-in-comment", {"a.ts": IMPORT + HEAD + "// flagsmith.trackEvent<string>('Checkout_Completed');\nflagsmith.trackEvent('checkout_completed');" + FLUSH}, M,
     {("PASS", "Event/metric match")}, "KEEP RUNNING", None),
    ("optional-chaining", {"a.js": IMPORT + HEAD + "flagsmith?.trackEvent('Checkout_Completed');" + FLUSH}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID",
     ("a.js", ["-flagsmith?.trackEvent('Checkout_Completed');", "+flagsmith?.trackEvent('checkout_completed');"])),
    ("multiple-metrics-one-tracked", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('checkout_completed');" + FLUSH},
     ["checkout_completed", "add_to_cart"], {NEVER}, "INVALID", None),
    ("multiple-metrics-with-dynamic-call", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('checkout_completed');\nflagsmith.trackEvent(other);" + FLUSH},
     # checkout_completed is confirmed (PASS); add_to_cart may be sent by the dynamic call (UNKNOWN, not FAIL)
     ["checkout_completed", "add_to_cart"], {("PASS", "Event/metric match"), ("UNKNOWN", "Dynamic event name"), NOT_EST},
     "KEEP RUNNING", None),
    ("reserved-name", {"a.js": IMPORT + HEAD + "flagsmith.trackEvent('$checkout_completed');" + FLUSH}, M,
     {("FAIL", "Reserved event name"), NEVER}, "INVALID", None),
    ("cross-file", {"a.js": IMPORT + HEAD + FLUSH, "b.js": IMPORT + "flagsmith.trackEvent('Checkout_Completed');\n"}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID",
     ("b.js", ["-flagsmith.trackEvent('Checkout_Completed');", "+flagsmith.trackEvent('checkout_completed');"])),
    ("malformed-source-before-call", {"a.js": IMPORT + HEAD + "const s = 'unterminated\nflagsmith.trackEvent('Checkout_Completed');" + FLUSH}, M,
     {("UNKNOWN", "Event call in ambiguous code"), NOT_EST}, "KEEP RUNNING", None),
    # receivers
    ("renamed-default-import", {"a.js": "import fs from '@flagsmith/flagsmith';\nfs.trackEvent('Checkout_Completed');\n"}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID",
     ("a.js", ["-fs.trackEvent('Checkout_Completed');", "+fs.trackEvent('checkout_completed');"])),
    ("require-assignment", {"a.js": "const fs = require('flagsmith');\nfs.trackEvent('Checkout_Completed');\n"}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID",
     ("a.js", ["-fs.trackEvent('Checkout_Completed');", "+fs.trackEvent('checkout_completed');"])),
    ("alias-of-sdk", {"a.js": IMPORT + "const fs = flagsmith;\nfs.trackEvent('Checkout_Completed');\n"}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID",
     ("a.js", ["-fs.trackEvent('Checkout_Completed');", "+fs.trackEvent('checkout_completed');"])),
    ("react-hook-instance", {"a.js": "import { useFlagsmith } from 'flagsmith/react';\nconst fs = useFlagsmith();\nfs.trackEvent('Checkout_Completed');\n"}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID",
     ("a.js", ["-fs.trackEvent('Checkout_Completed');", "+fs.trackEvent('checkout_completed');"])),
    # no experiment code in this file, so "no Flagsmith call" is UNKNOWN (WARNING applies only alongside experiment code)
    ("flagsmith-name-bound-to-other-library", {"a.js": "import flagsmith from 'some-analytics';\nflagsmith.trackEvent('Checkout_Completed');\n"}, M,
     {("UNKNOWN", "Conversion event")}, "KEEP RUNNING", None),
    ("flagsmith-name-assigned-from-unknown", {"a.js": "const flagsmith = initAnalytics();\nflagsmith.trackEvent('Checkout_Completed');\n"}, M,
     {("UNKNOWN", "Event receiver not established"), NOT_EST}, "KEEP RUNNING", None),
    ("local-wrapper-module", {"a.js": "import flagsmith from './lib/flagsmith';\nflagsmith.trackEvent('Checkout_Completed');\n"}, M,
     {("UNKNOWN", "Event receiver not established"), NOT_EST}, "KEEP RUNNING", None),
    ("member-receiver", {"a.js": "this.client.trackEvent('Checkout_Completed');\n"}, M,
     {("UNKNOWN", "Event receiver not established"), NOT_EST}, "KEEP RUNNING", None),
    ("bare-call-unrelated-name", {"a.js": IMPORT + HEAD + "trackEvent('page_view');\nflagsmith.trackEvent('checkout_completed');" + FLUSH}, M,
     {("PASS", "Event/metric match")}, "KEEP RUNNING", None),
    ("method-definition-is-not-a-call", {"a.js": IMPORT + "class A { trackEvent(name) { return name; } }\nflagsmith.trackEvent('checkout_completed');\n"}, M,
     {("PASS", "Event/metric match")}, "KEEP RUNNING", None),
    ("same-line-duplicate-literal-no-unsafe-patch", {"a.js": IMPORT + "import mixpanel from 'mixpanel-browser';\n"
                                                     "mixpanel.trackEvent('Checkout_Completed'); flagsmith.trackEvent('Checkout_Completed');\n"}, M,
     {("FAIL", "Event name case mismatch")}, "INVALID", None),
]


@pytest.mark.parametrize("files,events,want,verdict,patch", [pytest.param(*c[1:], id=c[0]) for c in CASES])
def test_rf003_matrix(tmp_path, files, events, want, verdict, patch):
    rep, rf003, v, patches = run(tmp_path, files, events)
    assert rf003 == want
    assert v == verdict
    if patch is None:
        assert patches == []
    else:
        assert [p.file for p in patches] == [patch[0]] and changed(patches[0]) == patch[1]
    # never: uncertainty or another library turned into a FAIL/patch
    if NOT_EST in rf003 or ("UNKNOWN", "Dynamic event name") in rf003:
        assert NEVER not in rf003
    fixable = [x for x in rep.findings if x.rule_id == "RF003" and x.fixable]
    assert all(x.status == Status.FAIL and x.title == "Event name case mismatch" for x in fixable)


def test_mixpanel_and_jsx_never_get_a_patch(tmp_path):
    files = {"a.jsx": IMPORT + "import mixpanel from 'mixpanel-browser';\n" + HEAD + "mixpanel.trackEvent('Checkout_Completed');\n"
             "flagsmith.trackEvent('checkout_completed');" + FLUSH + "export const H = () => <p>trackEvent('Checkout_Completed')</p>;\n"}
    rep, rf003, v, patches = run(tmp_path, files)
    assert patches == [] and not any(x.fixable for x in rep.findings if x.rule_id == "RF003")
    assert ("FAIL", "Event name case mismatch") not in rf003


@pytest.mark.parametrize("arg,want", [
    ("'checkout_completed'", "checkout_completed"),
    ('"checkout_completed"', "checkout_completed"),
    ("`checkout_completed`", "checkout_completed"),
    (r"'it\'s'", "it's"),
    (r'"say \"hi\""', 'say "hi"'),
    (r"'back\\slash'", "back\\slash"),
    (r"'line\nbreak'", None),            # escape sequences other than quotes/backslash are not interpreted
    ("`${kind}_completed`", None),
    ("'checkout_' + 'completed'", None),
    ("'a' + b", None),
    ("getName()", None),
    ("name", None),
    ("'unterminated", None),
    ("'mismatched\"", None),
    ("''", ""),
])
def test_literal_accepts_only_one_complete_string(arg, want):
    assert literal(arg) == want
