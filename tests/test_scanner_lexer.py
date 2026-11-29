"""Final correctness patch: the bounded lexical map keeps comments, strings, template text and regex literals out of
the analysis; where it cannot be sure, the result is UNKNOWN. This is not a JavaScript parser."""
import random
import time
from pathlib import Path

import pytest

from referee.models import Status
from referee.scanner import AMBIGUOUS, CODE, COMMENT, REGEX, STRING, TEMPLATE, lex_js, scan


def kind_of(text, needle, nth=0):
    pos = -1
    for _ in range(nth + 1):
        pos = text.index(needle, pos + 1)
    return lex_js(text).kind(pos)


# --- lexer unit behaviour ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,needle,want", [
    pytest.param("x(); // trackEvent('a')\ny()", "trackEvent", COMMENT, id="line-comment"),
    pytest.param("x(); // c\ny()", "y()", CODE, id="code-after-line-comment"),
    pytest.param("/* a\n trackEvent('a')\n*/ y()", "trackEvent", COMMENT, id="multiline-block-comment"),
    pytest.param("/* a */ y()", "y()", CODE, id="code-after-block-comment"),
    pytest.param("s = \"trackEvent('a')\"; y()", "trackEvent", STRING, id="double-quoted"),
    pytest.param("s = 'it\\'s trackEvent'; y()", "trackEvent", STRING, id="escaped-quote"),
    pytest.param("s = 'it\\'s'; y()", "y()", CODE, id="code-after-escaped-quote"),
    pytest.param("s = 'a\\\\'; y()", "y()", CODE, id="escaped-backslash-before-quote"),
    pytest.param("s = 'a\\\nb'; y()", "y()", CODE, id="line-continuation-in-string"),
    pytest.param("s = `x trackEvent`; y()", "trackEvent", TEMPLATE, id="template-text"),
    pytest.param("s = `a ${trackEvent('e')} b`; y()", "trackEvent", CODE, id="template-substitution-is-code"),
    pytest.param("s = `a ${ {k: 1}.k } trackEvent`;", "trackEvent", TEMPLATE, id="braces-inside-substitution"),
    pytest.param("s = `a ${ `in ${b} trackEvent` } c`;", "trackEvent", TEMPLATE, id="nested-template"),
    pytest.param("r = /trackEvent\\(/g; y()", "trackEvent", REGEX, id="regex-literal"),
    pytest.param("r = /[/']/.test(s); y()", "y()", CODE, id="regex-class-with-slash-and-quote"),
    pytest.param("return /'/.test(s) && y()", "y()", CODE, id="regex-after-return"),
    pytest.param("z = a / b / c; y()", "y()", CODE, id="division"),
    pytest.param("z = f(a) / 2; // trackEvent", "trackEvent", COMMENT, id="division-then-comment"),
    pytest.param("s = 'unterminated\ntrackEvent('a')", "trackEvent", AMBIGUOUS, id="unterminated-string"),
    pytest.param("x(); /* never closed\ntrackEvent('a')", "trackEvent", AMBIGUOUS, id="unterminated-block-comment"),
    pytest.param("s = `never closed\ntrackEvent('a')", "trackEvent", AMBIGUOUS, id="unterminated-template"),
    pytest.param("s = `a ${ b\ntrackEvent('a')", "trackEvent", AMBIGUOUS, id="unterminated-substitution"),
    pytest.param("<p>Don't</p>\ntrackEvent('a')", "trackEvent", AMBIGUOUS, id="jsx-text-apostrophe"),
])
def test_lexical_kinds(text, needle, want):
    assert kind_of(text, needle) == want


def test_regions_are_sorted_and_disjoint_on_random_input():
    rng = random.Random(1999)
    pieces = ["a", " ", "\n", "/", "*", "'", '"', "`", "${", "}", "{", "\\", "(", ")", "=", "return ", "x / y"]
    for _ in range(2000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 80)))
        lx = lex_js(text)
        assert all(s < e for s, e in zip(lx.starts, lx.ends)), text
        assert all(e <= s2 for e, s2 in zip(lx.ends, lx.starts[1:])), text
        assert all(0 <= s and e <= len(text) for s, e in zip(lx.starts, lx.ends)), text
        assert all(k != AMBIGUOUS for k in lx.kinds[:-1]), text  # AMBIGUOUS can only be the final span


@pytest.mark.parametrize("build", [
    pytest.param(lambda: "a = 'x'; // c\n" * 70_000, id="strings-and-comments"),
    pytest.param(lambda: "s = `t ${a} u ${ {b: 1} }`;\n" * 35_000, id="templates"),
    pytest.param(lambda: "r = /a\\/b[/]/g; z = p / q;\n" * 40_000, id="regex-and-division"),
])
def test_lexer_is_fast_on_large_files(build):
    text = build()
    t = time.perf_counter()
    lex_js(text)
    assert time.perf_counter() - t < 3.0  # secondary evidence; one pass, C-level skipping between tokens


# --- rule-level effect: comments and strings no longer create findings ---------------------------------------------
def findings(tmp_path, files, events=("checkout_completed",)):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return scan(tmp_path, list(events)).findings


def by(fs, rule):
    return [(x.status, x.title) for x in fs if x.rule_id == rule]


EXP = "await flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');\n"


def test_commented_out_conversion_is_not_a_conversion(tmp_path):
    fs = findings(tmp_path, {"a.js": EXP + "// flagsmith.trackEvent('checkout_completed');\n"})
    assert (Status.PASS, "Event/metric match") not in by(fs, "RF003")


def test_conversion_next_to_a_comment_still_counts(tmp_path):
    fs = findings(tmp_path, {"a.js": EXP + "flagsmith.trackEvent('checkout_completed'); // trackEvent('Other')\n"
                                         "/* trackEvent('x') */ await flagsmith.flushEvents();\n"})
    assert (Status.PASS, "Event/metric match") in by(fs, "RF003") and not any(s == Status.FAIL for s, _ in by(fs, "RF003"))
    assert (Status.PASS, "Events flushed") in by(fs, "RF006")


def test_commented_out_flush_is_not_a_flush(tmp_path):
    fs = findings(tmp_path, {"a.js": EXP + "flagsmith.trackEvent('checkout_completed');\n// await flagsmith.flushEvents();\n"})
    assert (Status.PASS, "Events flushed") not in by(fs, "RF006")


def test_identify_inside_a_string_is_not_identification(tmp_path):
    fs = findings(tmp_path, {"a.js": "const help = \"call flagsmith.identify(user) first\";\nflagsmith.getExperimentFlag('f');\n"})
    assert not any(s == Status.PASS for s, _ in by(fs, "RF004"))


def test_call_on_the_same_line_as_a_string_is_found(tmp_path):
    fs = findings(tmp_path, {"a.js": EXP + "const s = \"trackEvent('Wrong')\"; flagsmith.trackEvent('checkout_completed');\n"})
    assert (Status.PASS, "Event/metric match") in by(fs, "RF003")


def test_commented_shell_command_is_ignored(tmp_path):
    fs = findings(tmp_path, {"setup.sh": "# flagsmith feature variant add f --value x --weight 0\n"
                                         "flagsmith feature variant add f --value y --key y --weight 0\n"}, ())
    assert by(fs, "RF002") == [(Status.PASS, "Variation keys")]


def test_ambiguous_file_is_reported_unknown(tmp_path):
    fs = findings(tmp_path, {"a.jsx": EXP + "const el = <p>Don't</p>;\nflagsmith.trackEvent('checkout_completed');\n"})
    amb = [x for x in fs if x.title == "Lexical analysis ambiguous"]
    assert len(amb) == 1 and amb[0].status == Status.UNKNOWN and amb[0].file == "a.jsx" and amb[0].line == 3


def test_demo_fixture_is_not_ambiguous():
    fs = scan(Path(__file__).parent.parent / "fixtures" / "live_experiment", ["checkout_completed"]).findings
    assert not any(x.title == "Lexical analysis ambiguous" for x in fs)
