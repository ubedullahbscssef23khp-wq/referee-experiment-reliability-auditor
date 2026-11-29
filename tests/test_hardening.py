"""Regression tests for Phase 1.1 (verdict safety, RF006 safety, identity, dependencies, approval)."""
import json, os, shutil, subprocess
from pathlib import Path
import pytest

from referee import approval
from referee.approval import ApprovalError, apply_patches, undo_last
from referee.models import FlagsmithDecision as D, Status as S, Verdict as V
from referee.patches import build_patches
from referee.scanner import scan
from referee.verdict import build_verdict
from conftest import hook_final_replace, make_symlink, statuses

FX = Path(__file__).parent.parent / "fixtures"
M = ["checkout_completed"]
LOCK3 = lambda v: json.dumps({"lockfileVersion": 3, "packages": {"node_modules/@flagsmith/flagsmith": {"version": v}}})
PKG = json.dumps({"dependencies": {"@flagsmith/flagsmith": "^12.4.0"}})
GOOD = "flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');\nflagsmith.trackEvent('purchase');\nawait flagsmith.flushEvents();\n"


# ================= Priority 1: verdict safety =================
def _verdict(mk, files, decision=D.WINNING, accept=()):
    return build_verdict(scan(mk(files), ["purchase"]), decision, "user-supplied", accept)

# Phase 1.2: a "clean" repo must carry evidence for every check, including variation keys (RF002);
# without the setup script RF002 is UNKNOWN, which now blocks SHIP-ELIGIBLE (see test_verdict_matrix.py).
SETUP = "flagsmith feature variant add f --value b --key b --weight 0\n"
BASE = {"package.json": PKG, "package-lock.json": LOCK3("12.4.1"), "a.js": GOOD, "setup.sh": SETUP}

def test_clean_repo_with_winning_is_ship_eligible(mk):
    assert _verdict(mk, BASE).verdict == V.SHIP_ELIGIBLE

def test_rf004_identify_order_warning_blocks_ship(mk):
    files = {**BASE, "a.js": "flagsmith.getExperimentFlag('f');\nflagsmith.identify(u);\nflagsmith.trackEvent('purchase');\nawait flagsmith.flushEvents();\n"}
    v = _verdict(mk, files)
    assert v.verdict == V.KEEP_RUNNING and any(fp.startswith("RF004@") for fp in v.unresolved)

def test_rf005_generated_identity_warning_blocks_ship(mk):
    files = {**BASE, "a.js": "flagsmith.identify(crypto.randomUUID());\nflagsmith.getExperimentFlag('f');\nflagsmith.trackEvent('purchase');\nawait flagsmith.flushEvents();\n"}
    v = _verdict(mk, files)
    assert v.verdict == V.KEEP_RUNNING and any(fp.startswith("RF005@") for fp in v.unresolved)

def test_explicit_review_can_accept_a_warning(mk):
    files = {**BASE, "a.js": "flagsmith.getExperimentFlag('f');\nflagsmith.identify(u);\nflagsmith.trackEvent('purchase');\nawait flagsmith.flushEvents();\n"}
    first = _verdict(mk, files)
    again = _verdict(mk, files, accept=first.unresolved)
    assert again.verdict == V.SHIP_ELIGIBLE and again.accepted == sorted(first.unresolved)

def test_fail_can_never_be_accepted(mk):
    files = {**BASE, "a.js": GOOD.replace("'purchase'", "'Purchase'")}
    r = scan(mk(files), ["purchase"])
    fp = [x.fingerprint for x in r.with_status(S.FAIL)]
    assert build_verdict(r, D.WINNING, "x", fp).verdict == V.INVALID

def test_unknown_is_not_success(mk):
    r = build_verdict(scan(mk(BASE)), D.WINNING, "x")  # no metric supplied -> RF003 UNKNOWN
    assert r.verdict == V.KEEP_RUNNING

def test_flagsmith_decision_is_reported_separately(mk):
    v = _verdict(mk, BASE)
    assert v.flagsmith_result == "winning" and v.flagsmith_result_source == "user-supplied" and v.referee_diagnosis == []

def test_heuristic_findings_are_labelled(mk):
    r = scan(mk(BASE), M)
    assert [x for x in r.findings if x.rule_id == "RF004" and x.heuristic]


# ================= Priority 2: RF006 safe remediation =================
def _rf006(mk, name, body, extra=None):
    r = scan(mk({name: body, **(extra or {})}))
    return [x for x in r.findings if x.rule_id == "RF006" and x.status == S.FAIL][0]

def test_rf006_esm_mjs_top_level_is_fixable(mk):
    assert _rf006(mk, "scripts/a.mjs", "flagsmith.trackEvent('x');\nprocess.exit(0);\n").fixable

def test_rf006_esm_via_package_type_module_is_fixable(mk):
    assert _rf006(mk, "scripts/a.js", "flagsmith.trackEvent('x');\nprocess.exit(0);\n",
                  {"package.json": json.dumps({"type": "module"})}).fixable

def test_rf006_commonjs_top_level_not_fixable(mk):
    fd = _rf006(mk, "scripts/a.js", "flagsmith.trackEvent('x');\nprocess.exit(0);\n")
    assert not fd.fixable and fd.meta.get("autofix_blocked")

def test_rf006_cjs_extension_not_fixable_even_with_module_type(mk):
    assert not _rf006(mk, "scripts/a.cjs", "flagsmith.trackEvent('x');\nprocess.exit(0);\n",
                      {"package.json": json.dumps({"type": "module"})}).fixable

def test_rf006_inside_async_function_is_fixable(mk):
    body = "async function main() {\n  flagsmith.trackEvent('x');\n  process.exit(0);\n}\nmain();\n"
    assert _rf006(mk, "scripts/a.js", body).fixable

def test_rf006_async_arrow_is_fixable(mk):
    assert _rf006(mk, "scripts/a.js", "const main = async () => {\n  flagsmith.trackEvent('x');\n  process.exit(0);\n};\n").fixable

def test_rf006_sync_function_not_fixable(mk):
    body = "function main() {\n  flagsmith.trackEvent('x');\n  process.exit(0);\n}\nmain();\n"
    assert not _rf006(mk, "scripts/a.js", body).fixable

def test_rf006_sync_callback_inside_async_function_not_fixable(mk):
    body = "async function main() {\n  items.forEach(function (i) {\n    flagsmith.trackEvent('x');\n    process.exit(0);\n  });\n}\n"
    assert not _rf006(mk, "scripts/a.js", body).fixable

def test_rf006_braceless_if_not_fixable(mk):
    body = "async function main() {\n  flagsmith.trackEvent('x');\n  if (bad)\n    process.exit(1);\n}\n"
    assert not _rf006(mk, "scripts/a.js", body).fixable

def test_rf006_exit_inside_then_callback_not_fixable(mk):
    body = "async function main() {\n  flagsmith.trackEvent('x');\n}\nmain().then(() => process.exit(0));\n"
    assert not _rf006(mk, "scripts/a.js", body).fixable

def test_rf006_ignores_braces_in_strings_and_comments(mk):
    body = "async function main() {\n  // } fake close\n  const s = '}{';\n  flagsmith.trackEvent('x');\n  process.exit(0);\n}\n"
    assert _rf006(mk, "scripts/a.js", body).fixable

def test_rf006_no_autofix_when_no_exit_call(mk):
    fd = _rf006(mk, "scripts/seed.js", "flagsmith.trackEvent('x');\n")
    assert not fd.fixable

@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_rf006_applied_patch_is_valid_javascript(tmp_path):
    d = tmp_path / "p"; shutil.copytree(FX / "broken_identity_flush", d)
    patches = build_patches(scan(d, M))
    apply_patches(d, patches, [p.patch_id for p in patches])
    assert subprocess.run(["node", "--check", str(d / "scripts/simulate.js")], capture_output=True).returncode == 0


# ================= Priority 3: identity analysis =================
def test_identity_in_unrelated_file_never_passes(mk):
    r = scan(mk({"a.js": "flagsmith.getExperimentFlag('f');", "b.js": "flagsmith.identify(u);"}))
    assert statuses(r, "RF004") == [S.UNKNOWN]

def test_identity_key_in_unrelated_object_is_not_an_identify(mk):
    r = scan(mk({"a.js": "const cfg = { identity: 'x' };\nflagsmith.getExperimentFlag('f');"}))
    assert statuses(r, "RF004") == [S.FAIL]

def test_identity_option_inside_init_counts_as_identify(mk):
    r = scan(mk({"a.js": "flagsmith.init({ environmentID: e, identity: u });\nflagsmith.getExperimentFlag('f');"}))
    assert statuses(r, "RF004") == [S.PASS]

@pytest.mark.parametrize("gen", ["uuidv4()", "uuid.v4()", "nanoid()", "Date.now().toString()", "Math.random()",
                                 "crypto.randomUUID()", "crypto.randomBytes(8).toString('hex')", "v4()", "faker.string.uuid()"])
def test_common_generators_detected(mk, gen):
    r = scan(mk({"a.js": f"flagsmith.identify({gen});"}))
    assert S.WARNING in statuses(r, "RF005")

def test_generated_identity_via_variable_is_flagged_as_heuristic(mk):
    r = scan(mk({"a.js": "const id = crypto.randomUUID();\nflagsmith.identify(id);"}))
    fd = [x for x in r.findings if x.rule_id == "RF005"][0]
    assert fd.status == S.WARNING and fd.heuristic and "variable 'id'" in fd.explanation

def test_stable_variable_identity_not_flagged(mk):
    r = scan(mk({"a.js": "const id = session.userId;\nflagsmith.identify(id);"}))
    assert statuses(r, "RF005") == [S.PASS]


# ================= Priority 4: dependency verification =================
def _rf001(mk, files):
    return [x for x in scan(mk(files)).findings if x.rule_id == "RF001"][0]

def test_lockfile_v3_old_version_fails_despite_good_range(mk):
    fd = _rf001(mk, {"package.json": PKG, "package-lock.json": LOCK3("12.3.5")})
    assert fd.status == S.FAIL and "12.3.5" in fd.explanation

def test_lockfile_v3_good_version_passes(mk):
    assert _rf001(mk, {"package.json": PKG, "package-lock.json": LOCK3("12.4.1")}).status == S.PASS

def test_lockfile_v1_format(mk):
    lock = json.dumps({"lockfileVersion": 1, "dependencies": {"@flagsmith/flagsmith": {"version": "12.2.0"}}})
    assert _rf001(mk, {"package.json": PKG, "package-lock.json": lock}).status == S.FAIL

def test_yarn_lock_classic(mk):
    y = '"@flagsmith/flagsmith@^12.4.0":\n  version "12.1.0"\n  resolved "x"\n'
    assert _rf001(mk, {"package.json": PKG, "yarn.lock": y}).status == S.FAIL

def test_yarn_lock_berry(mk):
    y = '"@flagsmith/flagsmith@npm:^12.4.0":\n  version: 12.5.0\n  resolution: "x"\n'
    assert _rf001(mk, {"package.json": PKG, "yarn.lock": y}).status == S.PASS

def test_pnpm_lock_importers_format(mk):
    p = "importers:\n  .:\n    dependencies:\n      '@flagsmith/flagsmith':\n        specifier: ^12.4.0\n        version: 12.0.1\n"
    assert _rf001(mk, {"package.json": PKG, "pnpm-lock.yaml": p}).status == S.FAIL

def test_node_modules_version_beats_lockfile(mk):
    files = {"package.json": PKG, "package-lock.json": LOCK3("12.4.1"),
             "node_modules/@flagsmith/flagsmith/package.json": json.dumps({"version": "12.0.0"})}
    assert _rf001(mk, files).status == S.FAIL

def test_pass_never_claimed_from_package_json_alone(mk):
    assert _rf001(mk, {"package.json": PKG}).status != S.PASS

def test_unparseable_lockfile_falls_back_to_declared_only(mk):
    assert _rf001(mk, {"package.json": PKG, "package-lock.json": "{not json"}).status == S.WARNING

def test_unsupported_ecosystem_is_unknown(mk):
    r = scan(mk({"go.mod": "module x\n"}))
    assert statuses(r, "RF001") == [S.UNKNOWN]


# ================= Priority 5: approval robustness =================
@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "r"; shutil.copytree(FX / "broken_event_name", d); return d

def _first(repo):
    patches = build_patches(scan(repo, M)); return patches, patches[0]

def test_path_traversal_rejected(repo):
    patches, p = _first(repo)
    bad = p.model_copy(update={"file": "../outside.js"})
    with pytest.raises(ApprovalError, match="Unsafe"):
        apply_patches(repo, [bad], [bad.patch_id])

def test_absolute_path_rejected(repo, tmp_path):
    patches, p = _first(repo)
    victim = tmp_path / "victim.js"; victim.write_text("x")
    bad = p.model_copy(update={"file": str(victim)})
    with pytest.raises(ApprovalError):
        apply_patches(repo, [bad], [bad.patch_id])
    assert victim.read_text() == "x"

def test_symlinked_file_rejected_and_target_untouched(repo, tmp_path):
    patches, p = _first(repo)
    outside = tmp_path / "outside.js"; outside.write_text((repo / p.file).read_text())
    (repo / p.file).unlink(); make_symlink(repo / p.file, outside)
    with pytest.raises(ApprovalError, match="symlink"):
        apply_patches(repo, patches, [p.patch_id])
    assert "Checkout_Completed" in outside.read_text()

def test_symlinked_directory_in_path_rejected(repo, tmp_path):
    patches, p = _first(repo)
    real = tmp_path / "realsrc"; shutil.move(str(repo / "src"), str(real)); make_symlink(repo / "src", real, is_dir=True)
    with pytest.raises(ApprovalError, match="symlink"):
        apply_patches(repo, patches, [p.patch_id])

def test_scanner_does_not_follow_symlinked_sources(tmp_path):
    d = tmp_path / "r"; d.mkdir(); out = tmp_path / "o.js"; out.write_text("flagsmith.trackEvent('x')")
    make_symlink(d / "link.js", out)
    assert scan(d).files_scanned == 0

def test_symlinked_referee_dir_rejected(repo, tmp_path):
    patches, p = _first(repo)
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir(); make_symlink(repo / ".referee", elsewhere, is_dir=True)
    with pytest.raises(ApprovalError, match="symlink"):
        apply_patches(repo, patches, [p.patch_id])
    assert "Checkout_Completed" in (repo / p.file).read_text()

def test_unknown_approved_id_rejected(repo):
    patches, _ = _first(repo)
    with pytest.raises(ApprovalError, match="not found"):
        apply_patches(repo, patches, ["deadbeef"])

def test_rejected_patch_leaves_files_untouched(repo):
    patches, p = _first(repo)
    before = (repo / p.file).read_text()
    with pytest.raises(ApprovalError):
        apply_patches(repo, patches, [])
    assert (repo / p.file).read_text() == before and not (repo / ".referee").exists()

def test_file_modified_after_scan_refused_nothing_written(repo):
    patches, p = _first(repo)
    f = repo / p.file; f.write_text(f.read_text() + "// edited\n")
    with pytest.raises(ApprovalError, match="changed since"):
        apply_patches(repo, patches, [p.patch_id])
    assert "Checkout_Completed" in f.read_text() and not (repo / ".referee").exists()

def test_interrupted_write_rolls_back_every_file(tmp_path, monkeypatch):
    d = tmp_path / "r"; shutil.copytree(FX / "broken_variation_key", d)
    (d / "src/checkout.js").write_text((FX / "broken_event_name/src/checkout.js").read_text())
    patches = build_patches(scan(d, M))
    assert len(patches) == 2
    originals = {p.file: (d / p.file).read_text() for p in patches}
    calls = {"n": 0}
    def flaky(real, src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real(src, dst)
    hook_final_replace(monkeypatch, flaky)
    with pytest.raises(ApprovalError, match="rolled back"):
        apply_patches(d, patches, [p.patch_id for p in patches])
    assert {p.file: (d / p.file).read_text() for p in patches} == originals
    assert not list(d.rglob(".referee-*.tmp"))  # no leaked temp files

def test_undo_recovers_after_apply_and_restores_exact_bytes(repo):
    patches, p = _first(repo)
    before = (repo / p.file).read_bytes()
    apply_patches(repo, patches, [p.patch_id])
    undo_last(repo)
    assert (repo / p.file).read_bytes() == before

def test_crlf_files_survive_apply_and_undo(tmp_path):
    d = tmp_path / "r"; d.mkdir()
    (d / "package.json").write_text(PKG)
    raw = b"flagsmith.identify(u);\r\nflagsmith.getExperimentFlag('f');\r\nflagsmith.trackEvent('Purchase');\r\nawait flagsmith.flushEvents();\r\n"
    (d / "a.js").write_bytes(raw)
    patches = build_patches(scan(d, ["purchase"]))
    apply_patches(d, patches, [patches[0].patch_id])
    assert b"\r\n" in (d / "a.js").read_bytes() and b"'purchase'" in (d / "a.js").read_bytes()
    undo_last(d)
    assert (d / "a.js").read_bytes() == raw
