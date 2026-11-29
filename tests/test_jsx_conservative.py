"""Phase 1.6 Batch F: JSX is not parsed. JSX *text* (between tags) is lexed as code, so code-like text there could
support a PASS. Where a JSX closing tag appears, lexing-dependent PASS findings in that file are UNKNOWN, and the file
gets an explicit RF000 finding; self-closing-only JSX and non-JSX files keep the previous policy."""
from pathlib import Path

import pytest

from referee.models import Status
from referee.scanner import scan

LEX_RULES = ("RF003", "RF004", "RF005", "RF006")


def _scan(tmp_path, name, text, events=("checkout_completed",)):
    (tmp_path / name).write_bytes(text.encode("utf-8"))
    return scan(tmp_path, list(events))


def _passes(rep):
    return [(x.rule_id, x.title, x.line) for x in rep.findings if x.rule_id in LEX_RULES and x.status == Status.PASS]


def _jsx_unknown(rep):
    return [x for x in rep.findings if x.rule_id == "RF000" and x.title == "JSX not analysed"]


@pytest.mark.parametrize("name,text", [
    pytest.param("a.jsx", "const help = (\n  <p>\n    flagsmith.identify(u); flagsmith.getExperimentFlag('f');\n"
                          "    flagsmith.trackEvent('checkout_completed'); flushEvents();\n  </p>\n);\n",
                 id="text-lines-before-the-closing-tag"),
    pytest.param("a.js", "const el = <p>flagsmith.identify(u); flagsmith.getExperimentFlag('f');</p>; const r = a / b;\n",
                 id="closing-tag-misread-as-a-closed-regex-no-ambiguity"),
])
def test_calls_written_as_jsx_text_never_yield_pass(tmp_path, name, text):
    rep = _scan(tmp_path, name, text)
    assert _passes(rep) == [], _passes(rep)
    assert _jsx_unknown(rep) and all(x.status == Status.UNKNOWN for x in _jsx_unknown(rep))


def test_real_code_in_a_file_with_jsx_text_is_reported_unknown_not_pass(tmp_path):
    rep = _scan(tmp_path, "a.jsx", "await flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');\n"
                                   "const el = <p>Hello</p>;\n")
    assert _passes(rep) == [] and _jsx_unknown(rep)  # conservative: JSX text is not analysed


def test_self_closing_jsx_only_keeps_its_passes(tmp_path):
    rep = _scan(tmp_path, "a.jsx", "await flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');\n"
                                   "const el = <Button label=\"x\" />;\n")
    assert ("RF004", "Identify before experiment flag", 2) in _passes(rep) and not _jsx_unknown(rep)


def test_non_jsx_ambiguity_keeps_passes_before_the_ambiguous_line(tmp_path):
    rep = _scan(tmp_path, "a.js", "await flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');\n"
                                  "const s = 'unterminated\n")
    assert ("RF004", "Identify before experiment flag", 2) in _passes(rep) and not _jsx_unknown(rep)


def test_html_closing_tag_inside_a_plain_string_is_treated_conservatively(tmp_path):
    """Documented false positive: '</div>' inside a string also marks the file (UNKNOWN, never PASS)."""
    rep = _scan(tmp_path, "a.js", "await flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');\n"
                                  "const html = \"<div></div>\";\n")
    assert _passes(rep) == [] and _jsx_unknown(rep)
