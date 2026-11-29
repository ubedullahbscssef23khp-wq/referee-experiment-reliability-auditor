from pathlib import Path
from referee.models import Status as S, Verdict
from referee.scanner import scan
from referee.verdict import build_verdict

FX = Path(__file__).parent.parent / "fixtures"
M = ["checkout_completed"]


def fails(name):
    return {x.rule_id for x in scan(FX / name, M).with_status(S.FAIL)}


def test_valid_fixture_has_no_fail_or_warn_or_unknown():
    r = scan(FX / "valid", M)
    assert not r.with_status(S.FAIL, S.WARNING, S.UNKNOWN)

def test_missing_key_fixture():
    assert fails("broken_variation_key") == {"RF002"}

def test_event_name_fixture():
    assert fails("broken_event_name") == {"RF003"}

def test_identity_flush_fixture():
    assert fails("broken_identity_flush") == {"RF005", "RF006"}

def test_every_finding_has_required_fields():
    for name in ["broken_variation_key", "broken_event_name", "broken_identity_flush"]:
        for x in scan(FX / name, M).with_status(S.FAIL):
            assert x.rule_id and x.severity and x.file and x.line and x.evidence and x.explanation and x.remediation

def test_invalid_verdict_on_broken_fixture():
    assert build_verdict(scan(FX / "broken_event_name", M)).verdict == Verdict.INVALID
