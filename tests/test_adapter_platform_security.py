"""Phase 1.2 workstreams A + B: CLI resolution/execution, encoding, error classification, secret redaction.

No test here invokes the real Flagsmith CLI or any network service: real subprocess tests run a fake
CLI shim from an isolated PATH, everything else injects a runner.
"""
import json, os, subprocess, sys
from pathlib import Path
import pytest

from referee import adapter as A
from referee.adapter import (FlagsmithAdapter, REDACTED, UnsafeArgument, check_batch_args, decode_output,
                             sanitize, sanitize_text)

WIN = os.name == "nt"
FAKE = "referee-fake-flagsmith"
FAKE_SCRIPT = r'''
import json, os, sys
marker = os.environ.get("FAKE_MARKER")
if marker:
    open(marker, "a").close()
args = sys.argv[1:]
if args[:1] == ["--version"]:
    sys.stdout.buffer.write("flagsmith version v9.9.9 \u2713 ok\n".encode("utf-8"))
elif args[:1] == ["bytes"]:
    sys.stdout.buffer.write(b"before \xff\xfe after\n")
elif args[:1] == ["fail"]:
    sys.stderr.buffer.write("Error: not logged in \u2717 Authorization: Api-Key LEAKME1234567890\n".encode("utf-8"))
    sys.exit(4)
else:
    sys.stdout.write(json.dumps(args))
'''


def cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    """Install a fake CLI named FAKE on an isolated PATH: a .cmd shim on Windows, a script elsewhere."""
    bindir = tmp_path / "bin"; bindir.mkdir()
    script = tmp_path / "fake_cli.py"; script.write_text(FAKE_SCRIPT, encoding="utf-8")
    if WIN:
        (bindir / f"{FAKE}.cmd").write_text(f'@"{sys.executable}" -I "{script}" %*\r\n', encoding="utf-8")
    else:
        sh = bindir / FAKE
        sh.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{script}" "$@"\n'); sh.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.chdir(tmp_path)  # Windows `which` also searches the current directory
    marker = tmp_path / "ran.marker"
    monkeypatch.setenv("FAKE_MARKER", str(marker))
    return FlagsmithAdapter(binary=FAKE), marker


# ======================= A1: resolution and execution =======================
@pytest.mark.skipif(not WIN, reason="Windows .cmd shims only exist on Windows")
def test_windows_cmd_shim_is_found_and_run(fake_cli):
    a, _ = fake_cli
    st = a.check_cli()
    assert st.ok and st.kind == "ok" and "v9.9.9" in st.detail

@pytest.mark.skipif(WIN, reason="POSIX script shim")
def test_posix_script_is_found_and_run(fake_cli):
    a, _ = fake_cli
    assert a.check_cli().ok

def test_argument_boundaries_are_preserved(fake_cli):
    a, _ = fake_cli
    path = "api/v1/environments/ENVKEY123/experiments/7/results/"
    st, raw = a._run(["api", path, "--flag=x"])
    assert st.ok and json.loads(raw) == ["api", path, "--flag=x"]

@pytest.mark.skipif(not WIN, reason="cmd.exe metacharacter guard applies to Windows batch launchers")
@pytest.mark.parametrize("bad", ["a&calc", "a|b", "a>b", "a<b", "a^b", "%PATH%", 'a"b', "a b", "(a)", "a!b", "a\nb", ""])
def test_unsafe_argument_never_reaches_batch_launcher(fake_cli, bad):
    a, marker = fake_cli
    st = a._exec(["api", bad])
    assert not st.ok and st.kind == "unsafe_argument" and not marker.exists()

@pytest.mark.skipif(not WIN, reason="cmd.exe launcher-path guard applies to Windows batch launchers")
@pytest.mark.parametrize("dirname", ["b&echo", "pct%OS%", "bang!x", "car^et"])
def test_launcher_path_with_metacharacters_is_refused(tmp_path, monkeypatch, dirname):
    """QA finding: a PATH directory such as `b&echo` made cmd.exe split the command line."""
    bindir = tmp_path / dirname; bindir.mkdir()
    marker = tmp_path / "ran.marker"
    (bindir / f"{FAKE}.cmd").write_text(f'@echo off\r\ntype nul > "{marker}"\r\necho fake\r\n', encoding="utf-8")
    monkeypatch.setenv("PATH", str(bindir)); monkeypatch.chdir(tmp_path)
    st = FlagsmithAdapter(binary=FAKE).check_cli()
    assert not st.ok and st.kind == "unsafe_argument" and not marker.exists()

@pytest.mark.skipif(not WIN, reason="Windows batch launcher")
def test_launcher_path_with_spaces_and_parentheses_is_allowed(tmp_path, monkeypatch):
    bindir = tmp_path / "Program Files (x86)" / "npm"; bindir.mkdir(parents=True)
    (bindir / f"{FAKE}.cmd").write_text("@echo off\r\necho fake ok\r\n", encoding="utf-8")
    monkeypatch.setenv("PATH", str(bindir)); monkeypatch.chdir(tmp_path)
    st = FlagsmithAdapter(binary=FAKE).check_cli()
    assert st.ok and st.detail == "fake ok"

def test_check_batch_args_only_applies_to_batch_files():
    check_batch_args(["/usr/bin/flagsmith", "a&b"])  # not a batch file: no shell involved, allowed
    if WIN:
        with pytest.raises(UnsafeArgument):
            check_batch_args([r"C:\x\flagsmith.CMD", "a&b"])
        check_batch_args([r"C:\x\flagsmith.cmd", "api", "api/v1/environments/K_1-2.x/experiments/7/results/"])

def test_default_runner_never_uses_shell(monkeypatch, tmp_path):
    seen = {}
    def fake_run(argv, **kw):
        seen.update(kw, argv=argv)
        return subprocess.CompletedProcess(argv, 0, b"ok", b"")
    monkeypatch.setattr(A.shutil, "which", lambda name: str(tmp_path / "flagsmith"))
    monkeypatch.setattr(A.subprocess, "run", fake_run)
    A.default_runner(["flagsmith", "--version"], None)
    assert seen["shell"] is False and isinstance(seen["argv"], list) and seen["argv"][0] == str(tmp_path / "flagsmith")

def test_missing_executable_is_not_found(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path)); monkeypatch.chdir(tmp_path)
    st = FlagsmithAdapter(binary="definitely-not-installed-referee-xyz").check_cli()
    assert not st.ok and st.kind == "not_found"


# ======================= A2: encoding =======================
def test_decode_output_policy():
    assert decode_output("\u2713 ok".encode("utf-8")) == "\u2713 ok"
    assert decode_output(b"a \xff\xfe b") == "a \ufffd\ufffd b"  # invalid bytes -> U+FFFD, never raises
    assert decode_output(None) == "" and decode_output(b"") == ""

def test_real_process_non_ascii_output(fake_cli):
    a, _ = fake_cli
    assert "\u2713" in a.check_cli().detail

def test_real_process_invalid_bytes_are_replaced(fake_cli):
    a, _ = fake_cli
    st = a._exec(["bytes"])
    assert st.ok and st.detail == "before \ufffd\ufffd after"


# ======================= A3: error classification =======================
def test_timeout_is_reported_as_timeout():
    def runner(argv, stdin): raise subprocess.TimeoutExpired(argv, 60)
    st = FlagsmithAdapter(runner).check_cli()
    assert not st.ok and st.kind == "timeout"

def test_os_error_is_reported_not_raised():
    def runner(argv, stdin): raise PermissionError(13, "Access is denied")
    st = FlagsmithAdapter(runner).check_cli()
    assert not st.ok and st.kind == "os_error" and "denied" in st.detail

def test_nonzero_exit_without_output_is_a_failure():
    st = FlagsmithAdapter(lambda a, s: cp(3)).check_cli()
    assert not st.ok and st.kind == "error" and "status 3" in st.detail

def test_auth_failure_is_distinguished_from_executable_failure():
    assert FlagsmithAdapter(lambda a, s: cp(1, "", "Error: not logged in")).validate_auth().kind == "auth"
    assert FlagsmithAdapter(lambda a, s: cp(1, "", "panic: segmentation fault")).validate_auth().kind == "error"
    def missing(a, s): raise FileNotFoundError
    assert FlagsmithAdapter(missing).validate_auth().kind == "not_found"

def test_real_process_failure_is_sanitized(fake_cli):
    a, _ = fake_cli
    st = a._exec(["fail"])
    assert not st.ok and "LEAKME1234567890" not in st.detail and REDACTED in st.detail and "not logged in" in st.detail

def test_malformed_results_output_is_preserved_not_crashing():
    res = FlagsmithAdapter(lambda a, s: cp(0, "<html>not json</html>")).get_results("ENVKEY", 7)
    assert res.raw == "<html>not json</html>" and res.decision is None

@pytest.mark.parametrize("env,exp", [("../../x", 7), ("a b", 7), ("ok", "7;rm"), ("ok", "-1"), ("", 7)])
def test_invalid_results_arguments_are_rejected_before_running(env, exp):
    calls = []
    with pytest.raises(ValueError):
        FlagsmithAdapter(lambda a, s: calls.append(a) or cp(0, "{}")).get_results(env, exp)
    assert calls == []

def test_results_failure_message_hides_environment_key():
    env = "fAkEeNvKeY0123456789ab"
    runner = lambda a, s: cp(1, "", f"404 for api/v1/environments/{env}/experiments/7/results/ (env {env})")
    with pytest.raises(RuntimeError) as ei:
        FlagsmithAdapter(runner).get_results(env, 7)
    assert env not in str(ei.value) and REDACTED in str(ei.value) and "404" in str(ei.value)

def test_results_payload_echoing_environment_key_is_redacted():
    env = "fAkEeNvKeY0123456789ab"
    out = json.dumps({"environment": env, "note": f"key {env}", "headers": {"Authorization": "Api-Key ABCDEFGH12345678"}})
    res = FlagsmithAdapter(lambda a, s: cp(0, out)).get_results(env, 7)
    dumped = json.dumps(res.model_dump(mode="json"))
    assert env not in dumped and "ABCDEFGH12345678" not in dumped


# ======================= B: redaction =======================
# (input, complete secret that must vanish, nearby text that must stay readable)
LEAKS = [
    ("Authorization: Api-Key abcdef1234567890", "abcdef1234567890", "Authorization: Api-Key"),
    ("authorization:   bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln", "authorization:"),
    ("AUTHORIZATION:Bearer\tTOKEN_value_42", "TOKEN_value_42", "AUTHORIZATION:"),
    ("Api-Key: sk_live_ABCdef123456\nstatus=401", "sk_live_ABCdef123456", "status=401"),
    # QA-reported shapes (underscore-prefixed names, quoted/punctuated values after a scheme, escaped quotes)
    ("FLAGSMITH_API_KEY=Zq9Xw8Vy7Ut6Sr5Q next", "Zq9Xw8Vy7Ut6Sr5Q", "next"),
    ("FLAGSMITH_ENVIRONMENT_KEY=fAkEeNvKeY0123456789ab;", "fAkEeNvKeY0123456789ab", "FLAGSMITH_ENVIRONMENT_KEY="),
    ("FLAGSMITH_SERVER_KEY: srvKEY998877", "srvKEY998877", "FLAGSMITH_SERVER_KEY"),
    ("bearer_token=bt_ABCDEF123", "bt_ABCDEF123", "bearer_token="),
    ("my_token=mt_ZYXW9876 ok", "mt_ZYXW9876", " ok"),
    ("secret_key: sk_QWERTY1234", "sk_QWERTY1234", "secret_key"),
    ("token_value=tv_55443322", "tv_55443322", "token_value"),
    ("Set-Cookie: csrftoken=ct_AAAA1111; Path=/", "ct_AAAA1111", "Set-Cookie:"),
    ('Authorization: Api-Key "QuotedKey123"', "QuotedKey123", "Authorization:"),
    ('Authorization: "Api-Key" ScatteredKey123', "ScatteredKey123", "Authorization:"),
    ("Authorization: Api-Key: ColonKey123", "ColonKey123", "Authorization:"),
    ("Authorization: Bearer: ColonBearer123", "ColonBearer123", "Authorization:"),
    ("Authorization: Api-Key ,CommaKey123", "CommaKey123", "Authorization:"),
    ('{"Authorization":"Api-Key \\"EscKey123\\""}', "EscKey123", '{"Authorization":'),
    ('{"api_key": "ab\\"EscVal987"}', "EscVal987", '{"api_key":'),
    ("PASSWORD => ArrowPw4567", "ArrowPw4567", "PASSWORD =>"),
    ("GET /flags?api_key=QueryKey7788&page=2", "QueryKey7788", "page=2"),
    # QA round 2: camelCase labels (regressed in the first rewrite), prose-prefix bypass, quoted curl header
    ("accessToken=atCAMEL12345 done", "atCAMEL12345", "done"),
    ("authToken: auCAMEL12345", "auCAMEL12345", "authToken"),
    ("refreshToken=rfCAMEL12345", "rfCAMEL12345", "refreshToken="),
    ("sessionToken=ssCAMEL12345", "ssCAMEL12345", "sessionToken="),
    ("bearerToken=brCAMEL12345", "brCAMEL12345", "bearerToken="),
    ("apiToken=apCAMEL12345", "apCAMEL12345", "apiToken="),
    ("secretKey=skCAMEL12345", "skCAMEL12345", "secretKey="),
    ("password: Invalid!Pw998877", "Invalid!Pw998877", "password:"),
    ("token: null:Tk998877abc", "null:Tk998877abc", "token:"),
    ("password: True#Pw112233", "True#Pw112233", "password:"),
    ("token: expired Tk556677abc", "Tk556677abc", "token:"),
    ('curl -H "Cookie: a=1; sessionid=Sess12345678"', "Sess12345678", "curl -H"),
    ("sessionid=Sess87654321;", "Sess87654321", "sessionid="),
    # Phase 1.3: weak labels with token-like values, more separators, XML, space-separated, camel/snake variants
    ("pass=Hunter2x9z ok", "Hunter2x9z", " ok"),
    ("auth=Abc123Def456", "Abc123Def456", "auth="),
    ("Auth: Abc123Def456", "Abc123Def456", "Auth:"),
    ("key=Zq9Xw8Vy7Ut6Sr5Q", "Zq9Xw8Vy7Ut6Sr5Q", "key="),
    ("GET /x?key=Zq9Xw8Vy7Ut6Sr5Q&page=2", "Zq9Xw8Vy7Ut6Sr5Q", "page=2"),
    ("db_pass: Hunter2x9z", "Hunter2x9z", "db_pass:"),
    ("clientAuth=Abc123Def456", "Abc123Def456", "clientAuth="),
    ("smtpPass='Pw9988776655'", "Pw9988776655", "smtpPass="),
    ("<password>Hunter2x9z</password>", "Hunter2x9z", "<password>"),
    ("<apiKey>Zq9Xw8Vy7Ut6Sr5Q</apiKey> done", "Zq9Xw8Vy7Ut6Sr5Q", "</apiKey> done"),
    ("password -> Hunter2x9z", "Hunter2x9z", "password ->"),
    ("FLAGSMITH_API_KEY Zq9Xw8Vy7Ut6Sr5Q set", "Zq9Xw8Vy7Ut6Sr5Q", " set"),
    ("the token Tk9Xw8Vy7Ut6 was revoked", "Tk9Xw8Vy7Ut6", "was revoked"),
    ("password token Tk1234abcd99", "Tk1234abcd99", "password"),
    ("token%3DZq9Xw8Vy7Ut6Sr5Q", "Zq9Xw8Vy7Ut6Sr5Q", "token%3D"),
    ("X-Api-Key: 0123456789abcdef\nnext line", "0123456789abcdef", "next line"),
    ("x-api-key = q9w8e7r6t5y4", "q9w8e7r6t5y4", "x-api-key"),
    ("Authorization: Token tok_9f8e7d6c5b4a", "tok_9f8e7d6c5b4a", "Authorization: Token"),
    ("Proxy-Authorization: Basic dXNlcjpwYXNzd29yZDEy", "dXNlcjpwYXNzd29yZDEy", "Proxy-Authorization"),
    ("token=supersecretvalue123&page=2", "supersecretvalue123", "page=2"),
    ("password = 'hunter2hunter2' retry", "hunter2hunter2", "retry"),
    ('{"api_key": "abc123secret", "count": 3}', "abc123secret", '"count": 3'),
    ('{"Authorization": "Api-Key ser.LiveKey123456"}', "ser.LiveKey123456", '"Authorization"'),
    ("{'client_secret': 'cs_ABC 987 xyz'}", "cs_ABC 987 xyz", "client_secret"),
    ("client_secret: abcXYZ987654 # yaml", "abcXYZ987654", "# yaml"),
    ("using ser.AbCdEf1234567890xyz for env", "ser.AbCdEf1234567890xyz", "for env"),
    ("GET https://api.flagsmith.com/api/v1/environments/fAkEeNvKeY0123456789ab/experiments/7/results/ -> 404",
     "fAkEeNvKeY0123456789ab", "/experiments/7/results/ -> 404"),
    ("Bearer abcdefgh12345 rejected", "abcdefgh12345", "rejected"),
]

@pytest.mark.parametrize("text,secret,context", LEAKS, ids=[c[0][:28] for c in LEAKS])
def test_secret_is_fully_removed(text, secret, context):
    out = sanitize_text(text)
    assert REDACTED in out
    assert secret not in out
    for part in [secret[i:i + 8] for i in range(0, max(1, len(secret) - 7), 4)]:
        assert part not in out, f"fragment {part!r} of the secret leaked: {out!r}"
    assert context in out

def test_original_audit_exploit_is_closed():
    out = sanitize_text("Authorization: Api-Key abcdef1234567890")
    assert out == "Authorization: Api-Key [REDACTED]"

def test_multiple_mixed_secrets_in_one_input():
    secrets = ["abcdef1234567890", "eyJabc.def123.ghi", "ser.ServerKey99887766", "pw_Qwerty12345", "envKEY0987654321"]
    text = (f"req1 Authorization: Api-Key {secrets[0]}\n"
            f"req2 authorization: Bearer {secrets[1]}; key {secrets[2]}\n"
            f'body {{"password": "{secrets[3]}", "ok": true}}\n'
            f"url /api/v1/environments/{secrets[4]}/features/ done")
    out = sanitize_text(text)
    # the credential header redacts to end of line, so line 2's two secrets share one marker
    assert out.count(REDACTED) >= 4 and not any(s in out for s in secrets)
    assert out.splitlines()[0].startswith("req1") and '"ok": true' in out and out.endswith("/features/ done")

def test_known_secret_is_redacted_anywhere():
    out = sanitize_text("environment fAkEeNvKeY0123456789ab not found", ["fAkEeNvKeY0123456789ab"])
    assert out == f"environment {REDACTED} not found"

@pytest.mark.parametrize("plain", [
    "flagsmith version v2.0.0",
    "\u2713 Verified access to project 10001",
    "Invalid token provided; tokens: 5; total_tokens=7",
    "NAME   ID   ORGANISATION\nMy first project   10001   Org (10002)",
    "Run `flagsmith login` to authenticate",
    "Secret: not configured",
    "Error: Authorization: invalid (status 401)",
    "token: expired",
    "list environments/production",
    "see https://docs.flagsmith.com/environments/overview",
    "token_count=3",
    "password_policy=strict",
    "token_type: bearer",
    "token_endpoint: https://auth.example/x",
    "Status: Authorization: OK",
    # Phase 1.3 weak-label negatives: Flagsmith variation keys and modes must stay readable
    "key=buy_now",
    "key: checkout_button",
    "flagsmith feature variant add f --value b --key green_button --weight 0",
    "<key>buy_now</key>",
    "auth=disabled",
    "pass=3 fail=0",
    "FLAGSMITH_API_KEY is not set",
    "PASSWORD => [REDACTED]",
])
def test_ordinary_diagnostics_are_not_redacted(plain):
    assert sanitize_text(plain) == plain

# Explicit ids (Phase 1.4.3): auto-generated ids would embed these multi-kilobyte inputs, which exceeds the
# Windows PYTEST_CURRENT_TEST limit on pytest < 9.2. Each case already carries a descriptive name.
HOSTILE_REDACTION_INPUTS = [
    ("repeated label components", ("api_key_" * 20_000) + "=x"),   # hung (>300 s) with the first 1.2 rewrite
    ("long bare value", "token=" + "a" * 200_000),
    ("unclosed escaped quote", 'password = "' + "a\\" * 50_000),
    ("header without value", "Authorization:" + " " * 200_000),
    ("identifier spam without separator", "a_" * 50_000 + "token"),
    ("QA round-2 quadratic case", "token_" * 40_000),
    ("camelCase spam", "aB" * 100_000 + "=x"),
    ("many prose labels on one line", "token: not " * 50_000),
    ("many prose headers", "\n".join(["Authorization: invalid"] * 50_000)),
    ("unclosed xml elements", "<password>" + "x" * 5_000 + ("<a>" * 50_000)),
    ("many xml elements", "<key>buy_now</key>" * 30_000),
    ("space-separated strong labels", "token " * 100_000),
    ("weak labels", "key=buy_now " * 50_000),
    ("arrow separators", "password -> " * 50_000),
]


@pytest.mark.parametrize("name,text", HOSTILE_REDACTION_INPUTS, ids=[n for n, _ in HOSTILE_REDACTION_INPUTS])
def test_redaction_is_linear_on_hostile_input(name, text):
    """CLI output is untrusted: redaction must not be a denial-of-service (catastrophic regex backtracking)."""
    import time
    t = time.perf_counter()
    sanitize_text(text)
    assert time.perf_counter() - t < 5.0, f"{name} took too long"

def test_redaction_still_catches_secret_in_huge_label():
    out = sanitize_text(("x_" * 10_000) + "api_key=HugeLabelSecret1")
    assert "HugeLabelSecret1" not in out and out.endswith("api_key=" + REDACTED)

def test_sanitize_nested_structures_with_weak_and_strong_keys():
    obj = {"variant": {"key": "buy_now", "value": "b"},
           "creds": [{"key": "Zq9Xw8Vy7Ut6Sr5Q"}, {"dbPass": "Hunter2x9z"}, {"accessToken": "short"}],
           "auth": "disabled", "note": "FLAGSMITH_API_KEY Zq9Xw8Vy7Ut6Sr5Q"}
    clean = sanitize(obj)
    dumped = json.dumps(clean)
    assert clean["variant"]["key"] == "buy_now" and clean["auth"] == "disabled"           # useful context kept
    assert clean["creds"][0]["key"] == REDACTED and clean["creds"][1]["dbPass"] == REDACTED
    assert clean["creds"][2]["accessToken"] == REDACTED                                     # strong: always
    assert "Zq9Xw8Vy7Ut6Sr5Q" not in dumped and "Hunter2x9z" not in dumped

def test_sanitize_keeps_json_structure():
    obj = {"auth": "Authorization: Api-Key abcdef1234567890", "nested": [{"api_key": "x1y2z3w4"}], "n": 2}
    clean = sanitize(obj)
    assert clean["n"] == 2 and clean["nested"][0]["api_key"] == REDACTED
    assert "abcdef1234567890" not in json.dumps(clean)


# ======================= B5/B6: CLI output never shows credentials =======================
def test_adapter_check_never_prints_credentials(monkeypatch, capsys):
    from referee import cli
    secret = "LEAKME1234567890"
    def runner(argv, stdin):
        if "--version" in argv:
            return cp(0, f"flagsmith version v2.0.0 Authorization: Api-Key {secret}")
        return cp(1, "", f"Error: not logged in (Authorization: Bearer {secret})")
    monkeypatch.setattr(cli, "FlagsmithAdapter", lambda: FlagsmithAdapter(runner))
    code = cli.main(["adapter-check"])
    out = capsys.readouterr()
    assert code == 1 and secret not in out.out + out.err and "FAILED (auth)" in out.out
