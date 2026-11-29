"""Phase 1.2 workstream D2 (portable paths) and D3 (CLI exit codes)."""
import json, os, shutil, subprocess, sys
from pathlib import Path
import pytest

from referee import cli
from referee.approval import apply_patches, undo_last
from referee.models import FlagsmithDecision as D, Verdict as V, fingerprint, normalize_fingerprint, posix_rel
from referee.patches import build_patches
from referee.scanner import scan
from referee.verdict import build_verdict

FX = Path(__file__).parent.parent / "fixtures"
M = ["checkout_completed"]


# ======================= D2: portable paths =======================
def test_fingerprint_is_platform_independent():
    assert fingerprint("RF003", "src\\a\\b.js", 3) == fingerprint("RF003", "src/a/b.js", 3) == "RF003@src/a/b.js:3"
    assert normalize_fingerprint(" RF003@src\\a.js:3 ") == "RF003@src/a.js:3"
    assert posix_rel(None) is None and posix_rel("a\\b") == "a/b"

def test_scan_output_uses_posix_paths(tmp_path):
    shutil.copytree(FX / "broken_identity_flush", tmp_path / "apps" / "sim")
    r = scan(tmp_path, M)
    files = {x.file for x in r.findings if x.file}
    assert "apps/sim/scripts/simulate.js" in files and all("\\" not in f for f in files)
    dumped = json.loads(r.model_dump_json())
    assert all("\\" not in (f["file"] or "") for f in dumped["findings"])

def test_backslash_acceptance_from_old_windows_output_still_matches(mk):
    r = scan(mk({"src/a.js": "flagsmith.getExperimentFlag('f');\nflagsmith.identify(u);\n"}))
    rf004 = [x for x in r.findings if x.rule_id == "RF004"][0]
    assert rf004.fingerprint == "RF004@src/a.js:1"
    v = build_verdict(r, D.WINNING, "user-supplied", ["RF004@src\\a.js:1"])
    assert "RF004@src/a.js:1" in v.accepted

def test_patch_diff_headers_are_portable(tmp_path):
    d = tmp_path / "r"; shutil.copytree(FX / "broken_event_name", d)
    p = build_patches(scan(d, M))[0]
    assert p.file == "src/checkout.js" and "--- a/src/checkout.js" in p.diff and "+++ b/src/checkout.js" in p.diff

def test_posix_paths_still_resolve_for_apply_and_undo(tmp_path):
    d = tmp_path / "r"; shutil.copytree(FX / "broken_event_name", d)
    before = (d / "src" / "checkout.js").read_bytes()
    patches = build_patches(scan(d, M))
    assert apply_patches(d, patches, [patches[0].patch_id]) == ["src/checkout.js"]
    manifest = next((d / ".referee" / "backups").iterdir()) / "manifest.json"
    assert json.loads(manifest.read_text())["applied"][0]["file"] == "src/checkout.js"
    assert b"'checkout_completed'" in (d / "src" / "checkout.js").read_bytes()
    undo_last(d)
    assert (d / "src" / "checkout.js").read_bytes() == before

def test_nested_package_json_lookups_work_with_posix_keys(mk):
    """_module_type and locked_version look manifests up by rel path; both must use the same separators."""
    root = mk({"apps/x/package.json": json.dumps({"type": "module", "dependencies": {"@flagsmith/flagsmith": "^12.4.0"}}),
               "apps/x/package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {"node_modules/@flagsmith/flagsmith": {"version": "12.4.1"}}}),
               "apps/x/scripts/a.js": "flagsmith.trackEvent('x');\nprocess.exit(0);\n"})
    r = scan(root)
    rf006 = [x for x in r.findings if x.rule_id == "RF006"][0]
    rf001 = [x for x in r.findings if x.rule_id == "RF001"][0]
    assert rf006.fixable, "ESM detection via nested package.json failed"
    assert rf001.status.value == "PASS" and "12.4.1" in rf001.explanation


# ======================= D3: CLI exit codes =======================
def run(argv):
    return cli.main(argv)

def test_scan_exit_codes():
    assert run(["scan", str(FX / "valid"), "--metric-event", "checkout_completed"]) == 0
    assert run(["scan", str(FX / "broken_event_name"), "--metric-event", "checkout_completed"]) == 1

def test_verdict_invalid_exits_1(capsys):
    assert run(["verdict", str(FX / "broken_event_name"), "--metric-event", "checkout_completed",
                "--flagsmith-decision", "winning"]) == 1
    assert "VERDICT: INVALID" in capsys.readouterr().out

def test_verdict_ship_eligible_and_keep_running_exit_0(capsys):
    assert run(["verdict", str(FX / "valid"), "--metric-event", "checkout_completed", "--flagsmith-decision", "winning"]) == 0
    out = capsys.readouterr().out
    assert "VERDICT: SHIP-ELIGIBLE" in out and "Evidence basis   : verified" in out
    assert run(["verdict", str(FX / "valid"), "--metric-event", "checkout_completed"]) == 0
    assert "VERDICT: KEEP RUNNING" in capsys.readouterr().out

@pytest.mark.parametrize("bad", ["../x", "/abs", "."])
def test_invalid_exclude_is_a_usage_error(bad, capsys):
    assert run(["scan", str(FX / "valid"), "--exclude", bad]) == 2
    assert "Error:" in capsys.readouterr().err

def test_exclude_flag_reaches_scanner(capsys):
    assert run(["scan", str(FX / "broken_event_name"), "--metric-event", "checkout_completed", "--exclude", "src"]) == 0
    assert "checkout.js" not in capsys.readouterr().out

def test_adapter_check_fails_with_exit_1_when_cli_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path)); monkeypatch.chdir(tmp_path)  # no flagsmith reachable
    assert run(["adapter-check"]) == 1
    out = capsys.readouterr().out
    assert "cli: FAILED (not_found)" in out and "auth: skipped" in out

def test_adapter_check_success_exits_0(monkeypatch, capsys):
    from referee.adapter import FlagsmithAdapter
    ok = lambda a, s: subprocess.CompletedProcess(a, 0, "fine", "")
    monkeypatch.setattr(cli, "FlagsmithAdapter", lambda: FlagsmithAdapter(ok))
    assert run(["adapter-check"]) == 0

def test_adapter_check_results_failure_exits_1(monkeypatch, capsys):
    from referee.adapter import FlagsmithAdapter
    def runner(a, s):
        return subprocess.CompletedProcess(a, 1 if "api" in a else 0, "", "boom") if "api" in a else \
            subprocess.CompletedProcess(a, 0, "fine", "")
    monkeypatch.setattr(cli, "FlagsmithAdapter", lambda: FlagsmithAdapter(runner))
    assert run(["adapter-check", "--environment", "ENVKEY1", "--experiment", "7"]) == 1
    assert "results: FAILED" in capsys.readouterr().err

def test_adapter_check_argument_errors_exit_2(monkeypatch, capsys):
    from referee.adapter import FlagsmithAdapter
    ok = lambda a, s: subprocess.CompletedProcess(a, 0, "fine", "")
    monkeypatch.setattr(cli, "FlagsmithAdapter", lambda: FlagsmithAdapter(ok))
    assert run(["adapter-check", "--environment", "ENVKEY1"]) == 2
    assert run(["adapter-check", "--environment", "../bad", "--experiment", "7"]) == 2

def test_fix_dry_run_exits_0_and_changes_nothing(tmp_path, capsys):
    d = tmp_path / "r"; shutil.copytree(FX / "broken_event_name", d)
    before = (d / "src" / "checkout.js").read_bytes()
    assert run(["fix", str(d), "--metric-event", "checkout_completed"]) == 0
    assert (d / "src" / "checkout.js").read_bytes() == before and not (d / ".referee").exists()
    assert "Dry run" in capsys.readouterr().out

def test_fix_apply_without_terminal_is_refused(tmp_path, monkeypatch):
    d = tmp_path / "r"; shutil.copytree(FX / "broken_event_name", d)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert run(["fix", str(d), "--metric-event", "checkout_completed", "--apply"]) == 2
    assert not (d / ".referee").exists()

def test_fix_apply_with_stdin_from_null_device_is_refused_cleanly(tmp_path):
    """Phase 1.3: on Windows NUL reports isatty() == True, so the prompt hit EOF and raised an EOFError traceback."""
    d = tmp_path / "r"; shutil.copytree(FX / "broken_event_name", d)
    before = (d / "src" / "checkout.js").read_bytes()
    # run the source tree next to these tests (not whatever `referee` is installed), so the test exercises this code
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src")}
    p = subprocess.run([sys.executable, "-B", "-m", "referee", "fix", str(d), "--metric-event", "checkout_completed",
                        "--apply"], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=120)
    assert p.returncode == 2 and "Traceback" not in p.stderr and "Applied" not in p.stdout
    assert "no approval was received" in p.stderr or "needs a terminal" in p.stderr
    assert (d / "src" / "checkout.js").read_bytes() == before and not (d / ".referee").exists()

def test_undo_without_backups_exits_2(tmp_path):
    assert run(["undo", str(tmp_path)]) == 2

def test_end_to_end_subprocess_exit_codes():
    """Real interpreter, real argv parsing: exit status as a shell or CI job would see it.

    The child imports REFEREE from THIS source tree (explicit PYTHONPATH, Phase 1.4.3): it no longer depends on the
    package being installed in the interpreter, and can never exercise a stale installed copy instead."""
    src = str(Path(__file__).resolve().parent.parent / "src")
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": os.pathsep.join([src, *filter(None, [os.environ.get("PYTHONPATH")])])}
    origin = subprocess.run([sys.executable, "-B", "-c", "import referee; print(referee.__file__)"], env=env,
                            capture_output=True, text=True)
    assert Path(origin.stdout.strip()).resolve().is_relative_to(Path(src).resolve()), origin
    base = [sys.executable, "-B", "-m", "referee"]
    ok = subprocess.run(base + ["scan", str(FX / "valid"), "--metric-event", "checkout_completed"], env=env, capture_output=True)
    bad = subprocess.run(base + ["verdict", str(FX / "broken_event_name"), "--metric-event", "checkout_completed"],
                         env=env, capture_output=True)
    usage = subprocess.run(base + ["scan", "--exclude", "../x"], env=env, capture_output=True)
    assert (ok.returncode, bad.returncode, usage.returncode) == (0, 1, 2)
    # exit 2 must come from REFEREE's own validation, not from argparse rejecting an unknown flag
    assert b"must not contain '..'" in usage.stderr


@pytest.mark.parametrize("cmd", [["scan"], ["fix"], ["verdict", "--flagsmith-decision", "winning"]])
def test_nonexistent_or_file_path_is_a_usage_error(tmp_path, cmd, capsys):
    """QA finding 6: a mistyped path used to exit 0 and look like a clean audit."""
    missing = tmp_path / "does-not-exist"
    a_file = tmp_path / "f.txt"; a_file.write_text("x")
    assert run([cmd[0], str(missing), *cmd[1:]]) == 2
    assert run([cmd[0], str(a_file), *cmd[1:]]) == 2
    assert "not a directory" in capsys.readouterr().err


def test_exclusions_are_shown_in_scan_and_verdict_output(capsys):
    run(["scan", str(FX / "valid"), "--metric-event", "checkout_completed", "--exclude", "src"])
    assert "Excluded by --exclude (not audited): src" in capsys.readouterr().out
    run(["verdict", str(FX / "valid"), "--metric-event", "checkout_completed", "--exclude", "src"])
    out = capsys.readouterr().out
    assert "Excluded paths   : src (not audited)" in out and "Evidence basis   : verified" not in out
