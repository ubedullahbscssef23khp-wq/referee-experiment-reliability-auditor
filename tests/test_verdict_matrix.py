"""Phase 1.2 workstream D1: truth-table tests for the verdict evidence policy.

Central rule: absence of evidence is never evidence of correctness. Every WARNING/UNKNOWN blocks
SHIP-ELIGIBLE until fixed or explicitly accepted; a FAIL can never be accepted.
"""
import json
import pytest

from referee.models import (Finding, FlagsmithDecision as D, ScanReport, Severity as Sev, Status as S,
                            Verdict as V)
from referee.scanner import scan
from referee.verdict import build_verdict

W = D.WINNING


def fd(rule, status, sev, file="a.js", line=1):
    return Finding(rule_id=rule, title=rule, status=status, severity=sev, file=file, line=line,
                   explanation="x", remediation="x")


def rep(*findings):
    return ScanReport(root=".", files_scanned=1, findings=list(findings))


PASS = fd("RF000", S.PASS, Sev.INFO, line=9)

# (case id, findings, decision, accepted, expected verdict, expected evidence_basis)
MATRIX = [
    ("01 all PASS",                   [PASS],                                   W,    [],                       V.SHIP_ELIGIBLE, "verified"),
    ("02 FAIL present",               [PASS, fd("RF003", S.FAIL, Sev.HIGH)],    W,    [],                       V.INVALID,       "defective"),
    ("03 medium WARNING",             [PASS, fd("RF004", S.WARNING, Sev.MEDIUM)], W,  [],                       V.KEEP_RUNNING,  "incomplete"),
    ("04 high WARNING",               [PASS, fd("RF004", S.WARNING, Sev.HIGH)], W,    [],                       V.KEEP_RUNNING,  "incomplete"),
    ("05 low WARNING",                [PASS, fd("RF003", S.WARNING, Sev.LOW)],  W,    [],                       V.KEEP_RUNNING,  "incomplete"),
    ("06 info UNKNOWN",               [PASS, fd("RF002", S.UNKNOWN, Sev.INFO, None, None)], W, [],              V.KEEP_RUNNING,  "incomplete"),
    ("07 critical UNKNOWN",           [PASS, fd("RF004", S.UNKNOWN, Sev.MEDIUM)], W,  [],                       V.KEEP_RUNNING,  "incomplete"),
    ("07b high UNKNOWN",              [PASS, fd("RF004", S.UNKNOWN, Sev.HIGH)], W,    [],                       V.KEEP_RUNNING,  "incomplete"),
    ("07c accepted info UNKNOWN",     [PASS, fd("RF002", S.UNKNOWN, Sev.INFO, None, None)], W, ["RF002@-:-"],   V.SHIP_ELIGIBLE, "human-accepted"),
    ("10 accepted WARNING",           [PASS, fd("RF003", S.WARNING, Sev.LOW)],  W,    ["RF003@a.js:1"],         V.SHIP_ELIGIBLE, "human-accepted"),
    ("10b partial acceptance",        [PASS, fd("RF003", S.WARNING, Sev.LOW), fd("RF004", S.UNKNOWN, Sev.MEDIUM, line=2)],
                                                                                W,    ["RF003@a.js:1"],         V.KEEP_RUNNING,  "incomplete"),
    ("10c unrelated acceptance",      [PASS, fd("RF003", S.WARNING, Sev.LOW)],  W,    ["RF999@a.js:1"],         V.KEEP_RUNNING,  "incomplete"),
    ("11 FAIL + acceptance",          [PASS, fd("RF003", S.FAIL, Sev.HIGH)],    W,    ["RF003@a.js:1"],         V.INVALID,       "defective"),
    ("11b FAIL + other accepted",     [fd("RF003", S.FAIL, Sev.HIGH), fd("RF004", S.WARNING, Sev.MEDIUM, line=2)],
                                                                                W,    ["RF004@a.js:2"],         V.INVALID,       "defective"),
    ("12 inconclusive decision",      [PASS],                                   D.INCONCLUSIVE, [],             V.KEEP_RUNNING,  "verified"),
    ("12b losing decision",           [PASS],                                   D.LOSING, [],                   V.KEEP_RUNNING,  "verified"),
    ("13 no decision, all PASS",      [PASS],                                   None, [],                       V.KEEP_RUNNING,  "verified"),
    ("13b no decision, FAIL",         [fd("RF003", S.FAIL, Sev.HIGH)],          None, [],                       V.INVALID,       "defective"),
    ("13c no decision, accepted",     [PASS, fd("RF003", S.WARNING, Sev.LOW)],  None, ["RF003@a.js:1"],         V.KEEP_RUNNING,  "human-accepted"),
]


@pytest.mark.parametrize("case,findings,decision,accepted,verdict,basis", MATRIX, ids=[m[0] for m in MATRIX])
def test_verdict_truth_table(case, findings, decision, accepted, verdict, basis):
    v = build_verdict(rep(*findings), decision, "user-supplied" if decision else "none", accepted)
    assert v.verdict == verdict
    assert v.evidence_basis == basis
    if v.verdict == V.SHIP_ELIGIBLE:
        assert v.unresolved == [] and decision == W
    if any(f.status == S.FAIL for f in findings):
        assert v.verdict == V.INVALID


def test_human_acceptance_is_labelled_not_presented_as_verified():
    v = build_verdict(rep(PASS, fd("RF001", S.WARNING, Sev.LOW)), W, "user-supplied", ["RF001@a.js:1"])
    assert v.verdict == V.SHIP_ELIGIBLE and v.accepted == ["RF001@a.js:1"] and v.evidence_basis == "human-accepted"
    assert any("accepted by a human reviewer, not verified" in r for r in v.reasons)


def test_user_supplied_decision_is_recorded_as_such():
    v = build_verdict(rep(PASS), W, "user-supplied")
    assert v.flagsmith_result == "winning" and v.flagsmith_result_source == "user-supplied"
    assert build_verdict(rep(PASS)).flagsmith_result_source == "none"


def test_fail_fingerprint_never_appears_as_accepted():
    f = fd("RF003", S.FAIL, Sev.HIGH)
    v = build_verdict(rep(f), W, "user-supplied", [f.fingerprint])
    assert v.accepted == [] and v.verdict == V.INVALID


# ---- cases 8 and 9 on real scans (the audit's B5 reproduction) ----
PKG = json.dumps({"dependencies": {"@flagsmith/flagsmith": "^12.4.0"}})
GOOD = "flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');\nflagsmith.trackEvent('purchase');\nawait flagsmith.flushEvents();\n"
LOCK = json.dumps({"lockfileVersion": 3, "packages": {"node_modules/@flagsmith/flagsmith": {"version": "12.4.1"}}})
SETUP = "flagsmith feature variant add f --value b --key b --weight 0\n"


def test_08_unverified_sdk_version_blocks_ship(mk):
    r = scan(mk({"package.json": PKG, "a.js": GOOD, "setup.sh": SETUP}), ["purchase"])
    rf001 = [x for x in r.findings if x.rule_id == "RF001"][0]
    assert rf001.status == S.WARNING and rf001.severity == Sev.LOW  # declared range only
    v = build_verdict(r, W, "user-supplied")
    assert v.verdict == V.KEEP_RUNNING and rf001.fingerprint in v.unresolved


def test_09_unknown_variation_keys_block_ship(mk):
    r = scan(mk({"package.json": PKG, "package-lock.json": LOCK, "a.js": GOOD}), ["purchase"])
    rf002 = [x for x in r.findings if x.rule_id == "RF002"][0]
    assert rf002.status == S.UNKNOWN and rf002.severity == Sev.INFO
    v = build_verdict(r, W, "user-supplied")
    assert v.verdict == V.KEEP_RUNNING and rf002.fingerprint in v.unresolved


def test_audit_b5_reproduction_is_closed(mk):
    """Audit probe 'range_only_ship': range-only SDK version + no key evidence used to be SHIP-ELIGIBLE."""
    r = scan(mk({"package.json": PKG, "a.js": GOOD}), ["purchase"])
    assert build_verdict(r, W, "user-supplied").verdict == V.KEEP_RUNNING


def test_unread_source_blocks_verified_ship(mk):
    """QA finding 4: a source file that could not be read (here: not UTF-8) used to vanish silently and the
    verdict said SHIP-ELIGIBLE / verified, although that file contained an RF003 defect."""
    root = mk({"package.json": PKG, "package-lock.json": LOCK, "a.js": GOOD, "setup.sh": SETUP})
    (root / "b.js").write_bytes(b"flagsmith.trackEvent('Purchase'); // caf\xe9\n")
    r = scan(root, ["purchase"])
    v = build_verdict(r, W, "user-supplied")
    assert v.verdict == V.KEEP_RUNNING and v.evidence_basis == "incomplete" and "RF000@b.js:-" in v.unresolved


def test_exclusion_is_never_reported_as_verified(mk):
    """QA finding 5: --exclude turned an INVALID repo into SHIP-ELIGIBLE / verified with no trace."""
    root = mk({"package.json": PKG, "package-lock.json": LOCK, "a.js": GOOD, "setup.sh": SETUP,
               "legacy/b.js": "flagsmith.trackEvent('Purchase');\n"})
    assert build_verdict(scan(root, ["purchase"]), W, "user-supplied").verdict == V.INVALID
    v = build_verdict(scan(root, ["purchase"], exclude=["legacy"]), W, "user-supplied")
    assert v.verdict == V.SHIP_ELIGIBLE and v.evidence_basis == "human-accepted"
    assert any("excluded by the reviewer" in r and "legacy" in r for r in v.reasons)


def test_same_repo_with_full_evidence_is_ship_eligible(mk):
    r = scan(mk({"package.json": PKG, "package-lock.json": LOCK, "a.js": GOOD, "setup.sh": SETUP}), ["purchase"])
    v = build_verdict(r, W, "user-supplied")
    assert v.verdict == V.SHIP_ELIGIBLE and v.evidence_basis == "verified"
