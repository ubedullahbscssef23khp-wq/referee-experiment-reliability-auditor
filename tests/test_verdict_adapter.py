import subprocess
from pathlib import Path
from referee.adapter import FlagsmithAdapter, normalize_results, sanitize, sanitize_text
from referee.models import FlagsmithDecision as D, Verdict as V
from referee.scanner import scan
from referee.verdict import build_verdict

FX = Path(__file__).parent.parent / "fixtures"
M = ["checkout_completed"]


def cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def test_no_results_means_keep_running_never_ship():
    assert build_verdict(scan(FX / "valid", M)).verdict == V.KEEP_RUNNING

def test_ship_needs_winning_and_clean_scan():
    r = build_verdict(scan(FX / "valid", M), D.WINNING, "user-supplied")
    assert r.verdict == V.SHIP_ELIGIBLE and r.flagsmith_result_source == "user-supplied"

def test_winning_but_broken_instrumentation_is_invalid():
    assert build_verdict(scan(FX / "broken_event_name", M), D.WINNING, "user-supplied").verdict == V.INVALID

def test_winning_with_unknowns_does_not_ship():
    # no metric supplied -> RF003 UNKNOWN -> cannot ship
    assert build_verdict(scan(FX / "valid"), D.WINNING, "user-supplied").verdict == V.KEEP_RUNNING

def test_inconclusive_keeps_running():
    assert build_verdict(scan(FX / "valid", M), D.INCONCLUSIVE, "x").verdict == V.KEEP_RUNNING


def test_sanitize_redacts_secrets_in_dicts_and_text():
    out = sanitize({"api_key": "abc123", "nested": {"Authorization": "Api-Key zzzzzzzzzz"}, "ok": 1,
                    "msg": "token=supersecretvalue and Bearer abcdefgh12345"})
    s = str(out)
    assert "abc123" not in s and "zzzzzzzzzz" not in s and "supersecretvalue" not in s and "abcdefgh12345" not in s
    assert out["ok"] == 1

def test_normalize_preserves_unknown_fields_and_claims_no_decision():
    n = normalize_results({"weird_field": [1, 2], "token": "t0k3n12345"})
    assert n.decision is None and n.raw["weird_field"] == [1, 2] and "t0k3n12345" not in str(n.raw)
    assert n.top_level_keys == ["token", "weird_field"]

def test_adapter_uses_only_documented_results_path_and_sanitizes():
    calls = []
    def runner(argv, stdin):
        calls.append(argv)
        return cp(0, '{"x": 1, "secret": "shh"}')
    res = FlagsmithAdapter(runner).get_results("ENVKEY", 7)
    assert calls[0] == ["flagsmith", "api", "api/v1/environments/ENVKEY/experiments/7/results/"]
    assert res.raw == {"x": 1, "secret": "[REDACTED]"}

def test_adapter_auth_failure_and_missing_cli():
    assert not FlagsmithAdapter(lambda a, s: cp(1, "", "not logged in token=abcd1234efgh")).validate_auth().ok
    st = FlagsmithAdapter(lambda a, s: cp(1, "", "boom token=abcd1234efgh")).validate_auth()
    assert "abcd1234efgh" not in st.detail
    def missing(a, s): raise FileNotFoundError
    assert FlagsmithAdapter(missing).check_cli().detail.startswith("flagsmith CLI not found")
