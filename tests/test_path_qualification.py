"""Phase 1.6 Batch C: path-safety qualification on Windows without administrator rights.

Real symlinks cannot be created here (WinError 1314); those tests skip through conftest.make_symlink and are reported
as skipped, never as passed. Junctions need no privilege and exercise the same redirect checks for directories."""
import json
import os
import shutil
import stat
from pathlib import Path

import pytest

from conftest import make_junction, make_symlink
from referee import approval, scanner
from referee.approval import ApprovalError, _safe_target, apply_patches, undo_last
from referee.patches import build_patches
from referee.scanner import scan

FX = Path(__file__).parent.parent / "fixtures"
win_only = pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "repo"
    shutil.copytree(FX / "broken_event_name", d)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "victim.js").write_text("// outside\n")
    return d.resolve()


UNSAFE_STRINGS = {
    "parent-traversal": "../outside/victim.js",
    "nested-traversal": "src/../../outside/victim.js",
    "backslash-traversal": "src\\..\\..\\outside\\victim.js",
    "absolute-posix": "/etc/passwd",
    "absolute-windows": "C:\\Windows\\win.ini",
    "drive-relative": "C:outside\\victim.js",
    "unc": "\\\\server\\share\\x.js",
    "unc-forward-slashes": "//server/share/x.js",
    "device-namespace": "\\\\?\\C:\\x.js",
    "rooted-backslash": "\\outside\\victim.js",
    "home": "~/x.js",
    "empty": "",
}


@pytest.mark.parametrize("rel", list(UNSAFE_STRINGS.values()), ids=list(UNSAFE_STRINGS))
def test_unsafe_path_strings_are_refused(repo, rel):
    with pytest.raises(ApprovalError):
        _safe_target(repo, rel)


@win_only
@pytest.mark.parametrize("rel", ["NUL", "src/CON", "src/checkout.js:stream"])
def test_device_names_and_missing_streams_are_refused(repo, rel):
    with pytest.raises(ApprovalError):
        _safe_target(repo, rel)


@win_only
def test_case_variation_names_the_same_file_inside_the_repository(repo):
    t = _safe_target(repo, "SRC/CHECKOUT.JS")
    assert t.resolve() == (repo / "src" / "checkout.js").resolve() and os.path.samefile(t, repo / "src" / "checkout.js")


@win_only
@pytest.mark.parametrize("layout", ["junction-to-outside", "junction-inside-repo", "nested-junctions", "broken-junction"])
def test_junction_components_are_refused(repo, layout):
    outside = repo.parent / "outside"
    if layout == "junction-to-outside":
        make_junction(repo / "lnk", outside)
        rel = "lnk/victim.js"
    elif layout == "junction-inside-repo":
        make_junction(repo / "lnk", repo / "src")
        rel = "lnk/checkout.js"
    elif layout == "nested-junctions":
        (repo / "mid").mkdir()
        make_junction(repo / "mid" / "inner", outside)
        make_junction(repo / "outer", repo / "mid")
        rel = "outer/inner/victim.js"
    else:
        gone = repo.parent / "gone"
        gone.mkdir()
        make_junction(repo / "lnk", gone)
        gone.rmdir()
        rel = "lnk/victim.js"
    try:
        with pytest.raises(ApprovalError):
            _safe_target(repo, rel)
    finally:
        for p in ("lnk", "outer", "mid/inner"):
            if (repo / p).is_junction():
                os.rmdir(repo / p)
    assert (outside / "victim.js").read_text() == "// outside\n"


def test_symlinked_file_target_is_refused(repo):
    make_symlink(repo / "src" / "link.js", repo.parent / "outside" / "victim.js")  # skips without privilege
    with pytest.raises(ApprovalError):
        _safe_target(repo, "src/link.js")


def test_symlinked_directory_target_is_refused(repo):
    make_symlink(repo / "lnkdir", repo.parent / "outside", is_dir=True)  # skips without privilege
    with pytest.raises(ApprovalError):
        _safe_target(repo, "lnkdir/victim.js")


class _FakeStat:
    def __init__(self, mode, attrs=0, tag=0):
        self.st_mode, self.st_file_attributes, self.st_reparse_tag = mode, attrs, tag


@pytest.mark.parametrize("st,redirect", [
    pytest.param(_FakeStat(stat.S_IFLNK | 0o777), True, id="symlink"),
    pytest.param(_FakeStat(stat.S_IFDIR, 0x400, 0xA0000003), True, id="junction-mount-point"),
    pytest.param(_FakeStat(stat.S_IFREG, 0x400, 0xA000000C), True, id="symlink-reparse-tag"),
    pytest.param(_FakeStat(stat.S_IFREG, 0x400, 0x80000017), False, id="non-surrogate-reparse-wof"),
    pytest.param(_FakeStat(stat.S_IFDIR), False, id="directory"),
    pytest.param(_FakeStat(stat.S_IFREG | 0o644), False, id="file"),
])
def test_redirect_classification_simulated(st, redirect):
    """SIMULATED coverage (synthesized stat results), not real filesystem behaviour."""
    assert approval._is_redirect(st) is redirect and scanner._is_reparse_redirect_stat(st) is redirect


@win_only
@pytest.mark.parametrize("entry", ["../outside/victim.js", "C:\\Windows\\win.ini", "\\\\server\\share\\x.js", "lnk/x.js"])
def test_undo_refuses_an_unsafe_path_in_an_attacker_written_manifest(repo, entry):
    patches = build_patches(scan(repo, ["checkout_completed"]))
    apply_patches(repo, patches, [patches[0].patch_id])
    stamp = next((repo / ".referee" / "backups").iterdir())
    if entry.startswith("lnk/"):
        make_junction(repo / "lnk", repo.parent / "outside")
    manifest = json.loads((stamp / "manifest.json").read_text())
    manifest["applied"][0]["file"] = entry
    (stamp / "manifest.json").write_text(json.dumps(manifest))
    try:
        with pytest.raises(ApprovalError):
            undo_last(repo, force=True)
    finally:
        if (repo / "lnk").is_junction():
            os.rmdir(repo / "lnk")
    assert (repo.parent / "outside" / "victim.js").read_text() == "// outside\n"


@win_only
def test_scanner_does_not_follow_a_broken_or_nested_junction(repo):
    outside = repo.parent / "outside"
    (outside / "evil.js").write_text("flagsmith.trackEvent('checkout_completed');\n")
    gone = repo.parent / "gone"
    gone.mkdir()
    make_junction(repo / "broken", gone)
    gone.rmdir()
    (repo / "mid").mkdir()
    make_junction(repo / "mid" / "inner", outside)
    try:
        rep = scan(repo, ["checkout_completed"])
        assert not any(x.file and ("evil.js" in x.file or x.file.startswith(("broken", "mid/inner"))) for x in rep.findings
                       if x.rule_id != "RF000")
    finally:
        os.rmdir(repo / "broken")
        os.rmdir(repo / "mid" / "inner")
