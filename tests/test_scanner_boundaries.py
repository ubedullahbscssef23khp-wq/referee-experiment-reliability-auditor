"""Phase 1.2 workstream C: scan scope, exclusions, and repository boundaries (symlinks, junctions)."""
import json, os, shutil
from pathlib import Path
import pytest

from referee import scanner
from referee.models import Status as S
from referee.scanner import normalize_excludes, read_inside, scan
from conftest import make_junction, make_symlink, write

FX = Path(__file__).parent.parent / "fixtures"
M = ["checkout_completed"]
JS = "flagsmith.getExperimentFlag('f');\n"


def files_of(report):
    return {x.file for x in report.findings if x.file}


# ---------- ordinary traversal ----------
def test_ordinary_nested_directories_are_scanned(tmp_path):
    write(tmp_path, {"a/b/c/deep.js": JS, "top.js": JS})
    r = scan(tmp_path)
    assert r.files_scanned == 2 and {"a/b/c/deep.js", "top.js"} <= files_of(r) and r.skipped == []

def test_discovery_is_deterministic(tmp_path):
    """Regression guard (the old rglob-based walker was also deterministic)."""
    write(tmp_path, {f"d{i}/f{j}.js": JS for i in range(3) for j in range(3)})
    assert scan(tmp_path).model_dump_json() == scan(tmp_path).model_dump_json()
    order = [x.file for x in scan(tmp_path).findings if x.rule_id == "RF004"]
    assert order == sorted(order)


# ---------- default exclusions ----------
@pytest.mark.parametrize("d", ["_restore", ".venv", ".git", "__pycache__", ".pytest_cache", "node_modules", "venv"])
def test_default_excluded_directories(tmp_path, d):
    write(tmp_path, {f"{d}/x.js": JS, "src/app.js": JS})
    assert files_of(scan(tmp_path)) == {"src/app.js"}

@pytest.mark.parametrize("name", ["_restored/x.js", "restore/x.js", "src/_restore_utils/x.js", "my_venv/x.js", "builder/x.js"])
def test_similar_names_are_not_excluded(tmp_path, name):
    write(tmp_path, {name: JS})
    assert files_of(scan(tmp_path)) == {name}

def test_root_scan_with_restore_copy_reports_each_defect_once(tmp_path):
    shutil.copytree(FX / "broken_event_name", tmp_path, dirs_exist_ok=True)
    shutil.copytree(FX / "broken_event_name", tmp_path / "_restore" / "referee", dirs_exist_ok=True)
    fails = scan(tmp_path, M).with_status(S.FAIL)
    assert [(x.rule_id, x.file) for x in fails] == [("RF003", "src/checkout.js")]


# ---------- explicit exclusions ----------
def test_exclude_root_level_and_nested(tmp_path):
    write(tmp_path, {"gen/a.js": JS, "src/gen/b.js": JS, "src/generated/c.js": JS, "src/app.js": JS})
    r = scan(tmp_path, exclude=["gen", "src/gen"])
    assert files_of(r) == {"src/generated/c.js", "src/app.js"}

def test_exclude_single_file(tmp_path):
    write(tmp_path, {"src/a.js": JS, "src/b.js": JS})
    assert files_of(scan(tmp_path, exclude=["src/a.js"])) == {"src/b.js"}

def test_exclude_is_relative_to_root_not_a_name_match(tmp_path):
    write(tmp_path, {"gen/a.js": JS, "src/gen/b.js": JS})
    assert files_of(scan(tmp_path, exclude=["gen"])) == {"src/gen/b.js"}

def test_exclude_normalization():
    assert normalize_excludes(["./src/gen/", "src\\gen", "src//gen", "src/./gen"]) == ["src/gen"]

@pytest.mark.parametrize("bad", ["", ".", "./", "/abs", "C:/x", "c:\\x", "../x", "a/../b", "~/x"])
def test_invalid_exclusions_are_rejected(bad):
    with pytest.raises(ValueError):
        normalize_excludes([bad])


# ---------- redirections ----------
def test_symlinked_file_is_not_read(tmp_path):
    repo = tmp_path / "r"; repo.mkdir(); out = tmp_path / "outside.js"; out.write_text(JS)
    make_symlink(repo / "link.js", out)
    r = scan(repo)
    assert r.files_scanned == 0 and any(s.startswith("link.js:") for s in r.skipped)

def test_symlinked_directory_is_not_followed(tmp_path):
    repo = tmp_path / "r"; repo.mkdir(); out = tmp_path / "outside"; out.mkdir(); (out / "x.js").write_text(JS)
    make_symlink(repo / "vendor", out, is_dir=True)
    r = scan(repo)
    assert r.files_scanned == 0 and any(s.startswith("vendor:") for s in r.skipped)

def test_junction_to_outside_is_not_followed(tmp_path):
    """Reproduces the audit's B4 scenario: a junction inside the repo pointing at a directory outside it."""
    repo = tmp_path / "r"; repo.mkdir(); out = tmp_path / "outside"; out.mkdir(); (out / "leak.js").write_text(JS)
    make_junction(repo / "vendor", out)
    r = scan(repo)
    assert r.files_scanned == 0 and "vendor/leak.js" not in files_of(r)
    assert "vendor: symlink/junction not followed" in r.skipped

def test_junction_inside_repo_is_not_followed_and_target_scanned_once(tmp_path):
    write(tmp_path, {"real/app.js": JS})
    make_junction(tmp_path / "alias", tmp_path / "real")
    r = scan(tmp_path)
    audited = {x.file for x in r.findings if x.file and x.rule_id != "RF000"}
    assert r.files_scanned == 1 and audited == {"real/app.js"}
    # the junction itself is disclosed as unread evidence, not silently ignored
    assert [(x.rule_id, x.file) for x in r.findings if x.rule_id == "RF000"] == [("RF000", "alias")]

def test_junction_excluded_path_is_simply_skipped(tmp_path):
    repo = tmp_path / "r"; repo.mkdir(); out = tmp_path / "outside"; out.mkdir(); (out / "leak.js").write_text(JS)
    make_junction(repo / "vendor", out)
    r = scan(repo, exclude=["vendor"])
    assert r.skipped == [] and r.files_scanned == 0 and "vendor/leak.js" not in files_of(r)
    assert r.excluded == ["vendor"] and not [x for x in r.findings if x.rule_id == "RF000"]

def test_unread_paths_become_rf000_unknown_findings(tmp_path):
    repo = tmp_path / "r"; repo.mkdir(); out = tmp_path / "outside"; out.mkdir(); (out / "leak.js").write_text(JS)
    make_junction(repo / "vendor", out)
    (repo / "b.js").write_bytes(b"flagsmith.trackEvent('x'); // caf\xe9\n")
    rf000 = {(x.file, x.status) for x in scan(repo).findings if x.rule_id == "RF000"}
    assert rf000 == {("vendor", S.UNKNOWN), ("b.js", S.UNKNOWN)}

@pytest.mark.parametrize("name", ["node_modules", ".venv", "_restore"])
def test_redirected_default_skip_dir_is_silent_like_a_real_one(tmp_path, name):
    """QA round 2: a junction named node_modules/.venv must be skipped silently, as the real directory is."""
    repo = tmp_path / "r"; repo.mkdir(); out = tmp_path / "outside"; out.mkdir(); (out / "x.js").write_text(JS)
    make_junction(repo / name, out)
    r = scan(repo)
    assert r.skipped == [] and not [x for x in r.findings if x.rule_id == "RF000"] and r.files_scanned == 0

def test_package_json_with_utf8_bom_is_parsed(tmp_path):
    (tmp_path / "package.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(
        {"dependencies": {"@flagsmith/flagsmith": "^12.4.0"}}).encode())
    r = scan(tmp_path)
    assert r.skipped == [] and [x.rule_id for x in r.findings if x.rule_id == "RF001" and x.file == "package.json"]

def test_hard_linked_source_is_not_read_and_blocks_verified_ship(tmp_path):
    """Phase 1.3: a hard link is the same file as an entry that may live outside the repository. Before 1.3 its
    content was read and quoted as finding evidence (an outside secret appeared in REFEREE's output)."""
    from referee.models import FlagsmithDecision as D, Verdict as V
    from referee.verdict import build_verdict
    repo, outside = tmp_path / "r", tmp_path / "outside"; outside.mkdir()
    write(repo, {"package.json": json.dumps({"dependencies": {"@flagsmith/flagsmith": "^12.4.0"}}),
                 "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {"node_modules/@flagsmith/flagsmith": {"version": "12.4.1"}}}),
                 "a.js": "flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');\nflagsmith.trackEvent('purchase');\nawait flagsmith.flushEvents();\n",
                 "setup.sh": "flagsmith feature variant add f --value b --key b --weight 0\n"})
    secret = outside / "secret.js"
    secret.write_text("const AWS = 'AKIAOUTSIDESECRET'; flagsmith.trackEvent('Purchase');\n")
    os.link(secret, repo / "linked.js")
    r = scan(repo, ["purchase"])
    assert "AKIAOUTSIDESECRET" not in r.model_dump_json()                       # nothing of the outside file leaks
    rf000 = [x for x in r.findings if x.rule_id == "RF000"]
    assert [(x.file, x.status) for x in rf000] == [("linked.js", S.UNKNOWN)] and "hard-linked" in rf000[0].explanation
    assert not [x for x in r.findings if x.rule_id == "RF003" and x.file == "linked.js"]  # its content was not used
    v = build_verdict(r, D.WINNING, "user-supplied")
    assert v.verdict == V.KEEP_RUNNING and "RF000@linked.js:-" in v.unresolved
    (repo / "linked.js").unlink()                                               # same repo without the link: verified
    assert build_verdict(scan(repo, ["purchase"]), D.WINNING, "user-supplied").evidence_basis == "verified"

def test_irrelevant_redirected_file_is_not_reported(tmp_path):
    repo = tmp_path / "r"; repo.mkdir(); out = tmp_path / "logo.png"; out.write_bytes(b"\x89PNG")
    make_symlink(repo / "logo.png", out)
    assert scan(repo).skipped == []

def test_oversized_relevant_file_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(scanner, "MAX_BYTES", 10)
    write(tmp_path, {"big.js": JS})
    assert "big.js: too large" in scan(tmp_path).skipped

@pytest.mark.skipif(os.name != "nt", reason="case-insensitive matching applies to Windows only")
@pytest.mark.parametrize("d", ["_RESTORE", "Node_Modules", ".Git", ".VENV"])
def test_default_exclusions_are_case_insensitive_on_windows(tmp_path, d):
    write(tmp_path, {f"{d}/x.js": JS, "src/app.js": JS})
    assert files_of(scan(tmp_path)) == {"src/app.js"}

@pytest.mark.skipif(os.name != "nt", reason="case-insensitive matching applies to Windows only")
@pytest.mark.parametrize("ex", ["SRC/GEN", "src/Gen", "Src\\gen\\"])
def test_explicit_exclusions_are_case_insensitive_on_windows(tmp_path, ex):
    write(tmp_path, {"src/gen/b.js": JS, "src/app.js": JS})
    assert files_of(scan(tmp_path, exclude=[ex])) == {"src/app.js"}

def test_excluding_node_modules_also_skips_installed_version_lookup(tmp_path):
    write(tmp_path, {"package.json": json.dumps({"dependencies": {"@flagsmith/flagsmith": "^12.4.0"}}),
                     "node_modules/@flagsmith/flagsmith/package.json": json.dumps({"version": "12.5.0"})})
    assert [x.status for x in scan(tmp_path).findings if x.rule_id == "RF001"] == [S.PASS]
    fd = [x for x in scan(tmp_path, exclude=["node_modules"]).findings if x.rule_id == "RF001"][0]
    assert fd.status != S.PASS and "12.5.0" not in fd.explanation

def test_exclusions_are_recorded_in_the_report(tmp_path):
    write(tmp_path, {"legacy/a.js": JS})
    r = scan(tmp_path, exclude=["./legacy/"])
    assert r.excluded == ["legacy"] and json.loads(r.model_dump_json())["excluded"] == ["legacy"]

def test_node_modules_junction_to_outside_is_not_trusted(tmp_path):
    """RF001 reads node_modules/<pkg>/package.json directly; a junction out of the repo must not supply it."""
    repo = tmp_path / "r"; repo.mkdir()
    write(repo, {"package.json": json.dumps({"dependencies": {"@flagsmith/flagsmith": "^12.0.0"}})})
    out = tmp_path / "outside_pkg"; out.mkdir(); (out / "package.json").write_text(json.dumps({"version": "99.0.0"}))
    (repo / "node_modules" / "@flagsmith").mkdir(parents=True)
    make_junction(repo / "node_modules" / "@flagsmith" / "flagsmith", out)
    fd = [x for x in scan(repo).findings if x.rule_id == "RF001"][0]
    assert "99.0.0" not in fd.explanation and fd.status != S.PASS

def test_read_inside_rejects_paths_resolving_outside_root(tmp_path):
    repo = tmp_path / "r"; repo.mkdir(); out = tmp_path / "outside"; out.mkdir(); (out / "leak.js").write_text(JS)
    make_junction(repo / "vendor", out)
    text, why = read_inside(os.path.realpath(repo), repo / "vendor" / "leak.js", 10_000)
    assert text is None and "outside" in why

def test_read_inside_detects_file_swapped_after_check(tmp_path, monkeypatch):
    f = tmp_path / "a.js"; f.write_text(JS)
    real_fstat = os.fstat
    class Swapped:
        def __init__(self, st): self._st = st
        def __getattr__(self, k): return getattr(self._st, k)
        st_ino = property(lambda self: self._st.st_ino + 1)
    monkeypatch.setattr(scanner.os, "fstat", lambda fd: Swapped(real_fstat(fd)))
    text, why = read_inside(os.path.realpath(tmp_path), f, 10_000)
    assert text is None and why == "file changed during scan"

def test_read_inside_reads_regular_file_and_normalizes_newlines(tmp_path):
    f = tmp_path / "a.js"; f.write_bytes(b"x\r\ny\rz\n")
    assert read_inside(os.path.realpath(tmp_path), f, 100) == ("x\ny\nz\n", "")

def test_unreadable_files_are_reported_not_silently_dropped(tmp_path):
    write(tmp_path, {"package.json": "{not json"})
    (tmp_path / "bad.js").write_bytes(b"\xff\xfe\x00bad")
    r = scan(tmp_path)
    assert "package.json: invalid JSON" in r.skipped and "bad.js: not valid UTF-8" in r.skipped
