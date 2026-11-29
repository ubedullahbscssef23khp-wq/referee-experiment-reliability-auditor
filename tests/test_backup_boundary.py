""".referee write/read boundary (Phase 1.2 finding 12): backups, rollback and undo must never write to or read
from outside the repository, even when part of the backup tree is a symlink or a Windows directory junction.

Junction tests use REAL junctions (_winapi.CreateJunction) and run without special privileges on Windows.
Every rejection test checks observable state: nothing created/changed/deleted outside, source bytes unchanged,
no partial backup left behind.
"""
import contextlib
import json, os, shutil
from datetime import datetime as real_datetime
from pathlib import Path
import pytest

from referee import approval, cli
from referee.approval import ApprovalError, apply_patches, undo_last
from referee.patches import build_patches
from referee.scanner import scan
from conftest import hook_final_replace, make_junction, make_symlink

FX = Path(__file__).parent.parent / "fixtures"
M = ["checkout_completed"]
SRC = "src/checkout.js"


def snapshot(d: Path) -> dict:
    """Every entry under d (not following links) with its bytes, so any create/modify/delete is visible."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(d):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            out[p.relative_to(d).as_posix()] = p.read_bytes() if p.is_file() and not p.is_symlink() else "<dir>"
    return out


@pytest.fixture
def env(tmp_path):
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    shutil.copytree(FX / "broken_event_name", repo)
    outside.mkdir()
    (outside / "sentinel.txt").write_text("do not touch")
    return repo, outside


def _patches(repo):
    patches = build_patches(scan(repo, M))
    assert patches, "fixture should produce a patch"
    return patches


def assert_refused_cleanly(repo, outside, out_before, src_before, call, match):
    with pytest.raises(ApprovalError, match=match):
        call()
    assert snapshot(outside) == out_before, "something outside the repository was created, changed or deleted"
    assert (repo / SRC).read_bytes() == src_before, "repository source changed although the operation was refused"
    ref, backups = repo / ".referee", repo / ".referee" / "backups"
    real = lambda p: p.is_dir() and not p.is_junction() and not p.is_symlink()
    if real(ref) and real(backups):  # only a backup tree that really lives in the repo (never look through a link)
        # no partial backup: only links planted by the test itself may remain
        assert [p.name for p in backups.iterdir() if not (p.is_junction() or p.is_symlink())] == []


# ======================= A. normal operation still works =======================
def test_pre_existing_real_referee_directory_is_used(env):
    repo, outside = env
    (repo / ".referee" / "backups").mkdir(parents=True)
    original = (repo / SRC).read_bytes()
    patches = _patches(repo)
    assert apply_patches(repo, patches, [patches[0].patch_id]) == [SRC]
    stamp = next((repo / ".referee" / "backups").iterdir())
    assert (stamp / "files" / "src" / "checkout.js").read_bytes() == original  # backup is exact
    assert json.loads((stamp / "manifest.json").read_text())["state"] == "complete"
    undo_last(repo)
    assert (repo / SRC).read_bytes() == original

def test_rollback_restores_from_validated_backup(tmp_path, monkeypatch):
    d = tmp_path / "r"; shutil.copytree(FX / "broken_variation_key", d)
    (d / "src/checkout.js").write_text((FX / "broken_event_name/src/checkout.js").read_text())
    patches = build_patches(scan(d, M)); assert len(patches) == 2
    originals = {p.file: (d / p.file).read_bytes() for p in patches}
    n = {"c": 0}
    def flaky(real, a, b):
        n["c"] += 1
        if n["c"] == 2:
            raise OSError("disk full")
        return real(a, b)
    hook_final_replace(monkeypatch, flaky)
    with pytest.raises(ApprovalError, match="rolled back"):
        apply_patches(d, patches, [p.patch_id for p in patches])
    assert {f: (d / f).read_bytes() for f in originals} == originals
    undone = list((d / ".referee" / "backups").iterdir())
    assert len(undone) == 1 and undone[0].name.endswith(".undone")
    assert json.loads((undone[0] / "manifest.json").read_text())["state"] == "rolled_back"

def test_crlf_bytes_survive_backup_apply_and_undo(tmp_path):
    d = tmp_path / "r"; d.mkdir()
    (d / "package.json").write_text('{"dependencies": {"@flagsmith/flagsmith": "^12.4.0"}}')
    raw = b"flagsmith.identify(u);\r\nflagsmith.getExperimentFlag('f');\r\nflagsmith.trackEvent('Purchase');\r\n"
    (d / "a.js").write_bytes(raw)
    patches = build_patches(scan(d, ["purchase"]))
    apply_patches(d, patches, [patches[0].patch_id])
    stamp = next((d / ".referee" / "backups").iterdir())
    assert (stamp / "files" / "a.js").read_bytes() == raw
    undo_last(d)
    assert (d / "a.js").read_bytes() == raw


# ======================= B. malicious backup trees (real junctions) =======================
def test_referee_junction_to_outside_is_refused(env):
    """The original finding 12 exploit: backups used to be written into `outside`."""
    repo, outside = env
    make_junction(repo / ".referee", outside)
    patches = _patches(repo)
    assert_refused_cleanly(repo, outside, snapshot(outside), (repo / SRC).read_bytes(),
                           lambda: apply_patches(repo, patches, [patches[0].patch_id]), "junction")

def test_backups_junction_to_outside_is_refused(env):
    repo, outside = env
    (repo / ".referee").mkdir(); make_junction(repo / ".referee" / "backups", outside)
    patches = _patches(repo)
    assert_refused_cleanly(repo, outside, snapshot(outside), (repo / SRC).read_bytes(),
                           lambda: apply_patches(repo, patches, [patches[0].patch_id]), "junction")

def test_referee_symlink_to_outside_is_refused(env):
    repo, outside = env
    make_symlink(repo / ".referee", outside, is_dir=True)
    patches = _patches(repo)
    assert_refused_cleanly(repo, outside, snapshot(outside), (repo / SRC).read_bytes(),
                           lambda: apply_patches(repo, patches, [patches[0].patch_id]), "symlink")

def test_referee_junction_pointing_inside_repo_is_also_refused(env):
    """Even a redirect that stays inside the repo is refused: the backup tree must be REFEREE's own real folder."""
    repo, outside = env
    (repo / "elsewhere").mkdir(); make_junction(repo / ".referee", repo / "elsewhere")
    patches = _patches(repo)
    assert_refused_cleanly(repo, outside, snapshot(outside), (repo / SRC).read_bytes(),
                           lambda: apply_patches(repo, patches, [patches[0].patch_id]), "junction")
    assert list((repo / "elsewhere").iterdir()) == []

def test_referee_that_is_a_file_is_refused_cleanly(env):
    repo, outside = env
    (repo / ".referee").write_text("not a dir")
    patches = _patches(repo)
    assert_refused_cleanly(repo, outside, snapshot(outside), (repo / SRC).read_bytes(),
                           lambda: apply_patches(repo, patches, [patches[0].patch_id]), "not a directory")
    assert (repo / ".referee").read_text() == "not a dir"

def test_pre_existing_backup_stamp_junction_is_refused(env, monkeypatch):
    repo, outside = env
    fixed = real_datetime(2030, 1, 2, 3, 4, 5, 678901, tzinfo=approval.timezone.utc)
    class FixedDT:
        @staticmethod
        def now(tz=None): return fixed
    monkeypatch.setattr(approval, "datetime", FixedDT)
    stamp = fixed.strftime("%Y%m%dT%H%M%S%fZ")
    (repo / ".referee" / "backups").mkdir(parents=True)
    make_junction(repo / ".referee" / "backups" / stamp, outside)
    patches = _patches(repo)
    assert_refused_cleanly(repo, outside, snapshot(outside), (repo / SRC).read_bytes(),
                           lambda: apply_patches(repo, patches, [patches[0].patch_id]), "already exists")

def test_directory_swapped_for_junction_after_validation_is_detected(env, monkeypatch):
    """TOCTOU: when REFEREE creates .referee/backups/<stamp>/files/src, a racing process puts a junction there
    instead. The post-creation re-validation must catch it before any backup byte is written."""
    repo, outside = env
    real_mkdir = os.mkdir
    def racing_mkdir(path, *a, **kw):
        p = Path(path)
        if p.name == "src" and p.parent.name == "files":
            make_junction(p, outside)  # the attacker wins the race
            raise FileExistsError(path)
        return real_mkdir(path, *a, **kw)
    monkeypatch.setattr(approval.os, "mkdir", racing_mkdir)
    patches = _patches(repo)
    out_before, src_before = snapshot(outside), (repo / SRC).read_bytes()
    with pytest.raises(ApprovalError, match="junction"):
        apply_patches(repo, patches, [patches[0].patch_id])
    assert snapshot(outside) == out_before and (repo / SRC).read_bytes() == src_before
    assert list((repo / ".referee" / "backups").iterdir()) == []  # partial backup removed (junction unlinked, not followed)

def test_write_new_never_writes_through_an_existing_entry(tmp_path):
    victim = tmp_path / "victim.txt"; victim.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        approval._write_new(victim, b"overwrite")
    assert victim.read_bytes() == b"original"
    target_dir = tmp_path / "target"; target_dir.mkdir()
    make_junction(tmp_path / "planted", target_dir)
    with pytest.raises(OSError):
        approval._write_new(tmp_path / "planted", b"x")
    assert list(target_dir.iterdir()) == []


# ======================= B/C. undo never reads backups from outside =======================
def _plant_outside_backup(repo, outside):
    cur = (repo / SRC).read_text(encoding="utf-8")
    sha = approval.sha256(cur)
    stamp = outside / "backups" / "29990101T000000000000Z"
    (stamp / "files" / "src").mkdir(parents=True)
    (stamp / "files" / "src" / "checkout.js").write_text("// INJECTED\n")
    (stamp / "manifest.json").write_text(json.dumps({"state": "complete", "applied": [
        {"file": SRC, "sha_before": sha, "sha_after": sha}]}))

def test_undo_refuses_redirected_referee(env):
    """Reproduced before the fix: undo copied attacker-controlled content from outside into the repository."""
    repo, outside = env
    _plant_outside_backup(repo, outside)
    make_junction(repo / ".referee", outside)
    assert_refused_cleanly(repo, outside, snapshot(outside), (repo / SRC).read_bytes(), lambda: undo_last(repo), "junction")

def test_undo_refuses_redirected_stamp_directory(env):
    repo, outside = env
    _plant_outside_backup(repo, outside)
    (repo / ".referee" / "backups").mkdir(parents=True)
    make_junction(repo / ".referee" / "backups" / "29990101T000000000000Z", outside / "backups" / "29990101T000000000000Z")
    assert_refused_cleanly(repo, outside, snapshot(outside), (repo / SRC).read_bytes(), lambda: undo_last(repo), "junction")

def test_undo_refuses_redirected_component_inside_backup(env):
    repo, outside = env
    patches = _patches(repo)
    apply_patches(repo, patches, [patches[0].patch_id])
    stamp = next((repo / ".referee" / "backups").iterdir())
    after = (repo / SRC).read_bytes()
    (outside / "src").mkdir(); (outside / "src" / "checkout.js").write_text("// INJECTED\n")
    shutil.rmtree(stamp / "files" / "src")
    make_junction(stamp / "files" / "src", outside / "src")
    out_before = snapshot(outside)
    with pytest.raises(ApprovalError, match="not a regular file inside the backup folder"):
        undo_last(repo)
    assert (repo / SRC).read_bytes() == after and snapshot(outside) == out_before

def test_undo_refuses_hard_linked_backup_file(env):
    """QA final round: a backup file hard-linked to an outside file would restore outside content into the repo."""
    repo, outside = env
    patches = _patches(repo)
    apply_patches(repo, patches, [patches[0].patch_id])
    stamp = next((repo / ".referee" / "backups").iterdir())
    after = (repo / SRC).read_bytes()
    (outside / "secret.js").write_text("// OUTSIDE CONTENT VIA HARDLINK\n")
    backup = stamp / "files" / "src" / "checkout.js"
    backup.unlink(); os.link(outside / "secret.js", backup)
    out_before = snapshot(outside)
    with pytest.raises(ApprovalError, match="hard-linked"):
        undo_last(repo)
    assert (repo / SRC).read_bytes() == after and snapshot(outside) == out_before

# explicit ids (Phase 1.4.3): the 200,000-character input would otherwise become its own id and exceed the
# Windows PYTEST_CURRENT_TEST limit on pytest < 9.2
@pytest.mark.parametrize("content", ["{not json", '{"applied": 3}', "{}", "[]", '{"applied": [{"file": 5}]}',
                                     '{"applied": [{"file": "src/checkout.js"}]}', "[" * 200_000],
                         ids=["not-json", "applied-not-a-list", "empty-object", "top-level-list", "file-not-a-string",
                              "entry-missing-fields", "nested-200k-deep"])
def test_undo_with_malformed_manifest_is_a_clean_error(env, content, capsys):
    repo, _ = env
    patches = _patches(repo)
    apply_patches(repo, patches, [patches[0].patch_id])
    stamp = next((repo / ".referee" / "backups").iterdir())
    after = (repo / SRC).read_bytes()
    (stamp / "manifest.json").write_text(content)
    with pytest.raises(ApprovalError, match="malformed"):
        undo_last(repo)
    assert cli.main(["undo", str(repo)]) == 2 and "malformed" in capsys.readouterr().err
    assert (repo / SRC).read_bytes() == after

def test_rollback_from_swapped_backup_folder_is_refused_and_names_patched_files(tmp_path, monkeypatch):
    """A failed write whose backup folder was swapped for a junction must not restore from it, and must say
    exactly which files were left patched instead of implying a clean rollback."""
    d, outside = tmp_path / "r", tmp_path / "outside"
    shutil.copytree(FX / "broken_variation_key", d); outside.mkdir()
    (d / "src/checkout.js").write_text((FX / "broken_event_name/src/checkout.js").read_text())
    patches = build_patches(scan(d, M)); assert len(patches) == 2
    first = sorted(patches, key=lambda p: p.patch_id)[0].file
    n = {"c": 0}
    def flaky(real, a, b):
        n["c"] += 1
        if n["c"] == 2:
            stamp = next((d / ".referee" / "backups").iterdir())
            shutil.move(str(stamp), str(outside / "moved"))
            make_junction(stamp, outside / "moved")
            raise OSError("disk full")
        return real(a, b)
    hook_final_replace(monkeypatch, flaky)
    with pytest.raises(ApprovalError, match=f"rollback was refused.*Files left patched: {first}"):
        apply_patches(d, patches, [p.patch_id for p in patches])

def _race_open(monkeypatch, outside):
    """Real race: right before REFEREE opens the backup file, its parent directory becomes a junction to `outside`."""
    real_open = os.open
    def racing_open(path, flags, *a, **kw):
        p = Path(path)
        if p.name == "checkout.js" and p.parent.name == "src" and p.parent.parent.name == "files":
            shutil.rmtree(p.parent); make_junction(p.parent, outside)
        return real_open(path, flags, *a, **kw)
    monkeypatch.setattr(approval.os, "open", racing_open)

def test_race_at_open_is_detected_and_no_content_escapes(env, monkeypatch):
    """Second layer (Phase 1.3), tested on its own: with directory pinning disabled -- as on platforms without it
    (POSIX) -- the file opened through the swapped directory is verified before any byte is written. Before 1.3 the
    backup CONTENT was written outside and the patch was applied."""
    repo, outside = env
    monkeypatch.setattr(approval, "_pinned_dirs", lambda root, directory: contextlib.nullcontext(), raising=False)
    _race_open(monkeypatch, outside)
    patches = _patches(repo)
    before_names, src_before = set(snapshot(outside)), (repo / SRC).read_bytes()
    with pytest.raises(ApprovalError, match="changed concurrently"):
        apply_patches(repo, patches, [patches[0].patch_id])
    new = {k: v for k, v in snapshot(outside).items() if k not in before_names}
    assert all(v == b"" for v in new.values()), f"content written outside: {new}"   # at most an EMPTY file
    assert (outside / "sentinel.txt").read_text() == "do not touch"
    assert (repo / SRC).read_bytes() == src_before                                 # patch not applied
    assert list((repo / ".referee" / "backups").iterdir()) == []                      # no partial backup


def _attacker(log, action):
    """A concurrent process. Its failure is its own: it never raises into REFEREE."""
    try:
        action()
        log.append("swapped")
    except OSError as exc:
        log.append(f"blocked: {type(exc).__name__}")


def test_backup_directory_cannot_be_swapped_while_the_backup_file_is_created(env, monkeypatch):
    """Phase 1.3 accepted residual, a strict xfail until 1.4.3: swapping files/src for a junction right before the
    open made REFEREE create an EMPTY file outside the repository. Every directory from the repository root down is
    now pinned (opened without delete sharing) for the open and write, so the swap fails and the backup is written
    where it belongs."""
    repo, outside = env
    real_open, log = os.open, []
    def racing_open(path, flags, *a, **kw):
        p = Path(path)
        if p.name == "checkout.js" and p.parent.name == "src" and p.parent.parent.name == "files" and not log:
            _attacker(log, lambda: (shutil.rmtree(p.parent), make_junction(p.parent, outside)))
        return real_open(path, flags, *a, **kw)
    monkeypatch.setattr(approval.os, "open", racing_open)
    patches = _patches(repo)
    out_before, src_before = snapshot(outside), (repo / SRC).read_bytes()
    apply_patches(repo, patches, [patches[0].patch_id])
    assert log and log[0].startswith("blocked"), log
    assert snapshot(outside) == out_before
    stamp = next((repo / ".referee" / "backups").iterdir())
    assert (stamp / "files" / SRC).read_bytes() == src_before and (repo / SRC).read_bytes() != src_before


def test_target_directory_cannot_be_moved_during_the_atomic_replace(env, monkeypatch):
    """The other documented residual: after the temp file was verified, a process could move the target's directory
    away and leave a junction, so os.replace delivered the patched content through it. The directory chain is pinned
    across the replace as well."""
    repo, outside = env
    log = []
    def racing_replace(real_replace, a, b):
        if Path(b).name == "checkout.js" and Path(b).parent == repo / "src" and not log:
            _attacker(log, lambda: (os.rename(repo / "src", outside / "src"), make_junction(repo / "src", outside / "src")))
        return real_replace(a, b)
    hook_final_replace(monkeypatch, racing_replace)
    patches = _patches(repo)
    out_before, src_before = snapshot(outside), (repo / SRC).read_bytes()
    apply_patches(repo, patches, [patches[0].patch_id])
    assert log and log[0].startswith("blocked"), log
    assert snapshot(outside) == out_before
    assert (repo / "src").is_dir() and not (repo / "src").is_junction() and (repo / SRC).read_bytes() != src_before


def test_target_directory_cannot_be_moved_during_undo(env, monkeypatch):
    """Undo restores through _restore (temp file + os.replace): the same move-and-junction race must be blocked."""
    repo, outside = env
    patches = _patches(repo)
    original = (repo / SRC).read_bytes()
    apply_patches(repo, patches, [patches[0].patch_id])
    log = []
    def racing_replace(real_replace, a, b):
        if Path(b).name == "checkout.js" and Path(b).parent == repo / "src" and not log:
            _attacker(log, lambda: (os.rename(repo / "src", outside / "src"), make_junction(repo / "src", outside / "src")))
        return real_replace(a, b)
    hook_final_replace(monkeypatch, racing_replace)
    out_before = snapshot(outside)
    undo_last(repo)
    assert log and log[0].startswith("blocked"), log
    assert snapshot(outside) == out_before
    assert not (repo / "src").is_junction() and (repo / SRC).read_bytes() == original


def test_pinned_directories_cannot_be_removed_or_renamed(env):
    repo, _ = env
    d = repo / ".referee" / "pin" / "deep"; d.mkdir(parents=True)
    with approval._pinned_dirs(repo, d):
        for victim in (d, d.parent, repo / ".referee"):
            with pytest.raises(OSError):
                os.rename(victim, victim.with_name(victim.name + "-moved"))
        with pytest.raises(OSError):
            os.rmdir(d)
        (d / "ok.txt").write_text("REFEREE's own writes still work")
    os.rename(d, d.with_name("deep-moved"))  # released afterwards


def test_pinning_refuses_a_junction_on_the_path(env):
    repo, outside = env
    (repo / ".referee").mkdir(exist_ok=True)
    make_junction(repo / ".referee" / "planted", outside)
    with pytest.raises(ApprovalError, match="changed concurrently|redirect"):
        with approval._pinned_dirs(repo, repo / ".referee" / "planted" / "x"):
            pass
    assert (outside / "sentinel.txt").read_text() == "do not touch"

def test_undo_never_writes_through_a_hard_linked_target(env):
    """QA final re-review: undo used to copy INTO the target, so a target hard-linked to an outside file had that
    outside file overwritten. Restores now replace the directory entry instead."""
    repo, outside = env
    patches = _patches(repo)
    original = (repo / SRC).read_bytes()
    apply_patches(repo, patches, [patches[0].patch_id])
    victim = outside / "victim.js"
    shutil.copy2(repo / SRC, victim)
    (repo / SRC).unlink(); os.link(victim, repo / SRC)
    victim_before = victim.read_bytes()
    undo_last(repo)
    assert victim.read_bytes() == victim_before, "undo wrote through the hard link into a file outside the repo"
    assert (repo / SRC).read_bytes() == original and os.stat(repo / SRC).st_nlink == 1

# ======================= Phase 1.3: failure paths (real read-only files) =======================
import stat as _stat


def _tmps(d):
    return sorted(p.relative_to(d).as_posix() for p in d.rglob(".referee-*.tmp"))

# A read-only FILE blocks os.replace onto it only on Windows; on POSIX replacement depends on the directory's
# permissions, so these failure injections are Windows-specific (the logic is also covered by the monkeypatched,
# platform-independent tests in this section).
windows_readonly = pytest.mark.skipif(os.name != "nt", reason="read-only file attribute blocks os.replace only on Windows")

def _ro(p, on=True):
    os.chmod(p, _stat.S_IREAD if on else _stat.S_IREAD | _stat.S_IWRITE)

@windows_readonly
def test_apply_onto_read_only_target_leaves_no_temp_file(env):
    """Before 1.3: copymode made the temp file read-only, os.replace failed, the cleanup unlink failed too, and
    src/.referee-*.tmp was left behind."""
    repo, outside = env
    t = repo / SRC; before = t.read_bytes(); _ro(t)
    try:
        patches = _patches(repo)
        with pytest.raises(ApprovalError, match="all changes were rolled back") as ei:
            apply_patches(repo, patches, [patches[0].patch_id])
        assert t.read_bytes() == before and _tmps(repo) == []
        assert str(repo) not in str(ei.value) and str(outside.parent) not in str(ei.value)  # no absolute paths
    finally:
        _ro(t, False)

def test_failed_replace_after_temp_creation_removes_temp_and_keeps_target(env, monkeypatch):
    repo, _ = env
    before = (repo / SRC).read_bytes()
    def no_replace(a, b):
        raise OSError(28, "No space left on device", str(b))
    monkeypatch.setattr(approval.os, "replace", no_replace)
    with pytest.raises(OSError):
        approval._atomic_write(repo / SRC, "new content", repo.resolve())
    assert (repo / SRC).read_bytes() == before and _tmps(repo) == []

def test_temp_cleanup_never_removes_a_redirect(tmp_path):
    target = tmp_path / "target"; target.mkdir(); (target / "keep.txt").write_text("keep")
    make_junction(tmp_path / ".referee-x.tmp", target)
    assert approval._discard_tmp(str(tmp_path / ".referee-x.tmp")) == "it is no longer a regular file"
    assert (target / "keep.txt").read_text() == "keep" and (tmp_path / ".referee-x.tmp").exists()

@windows_readonly
def test_undo_onto_read_only_target_stops_cleanly_and_can_be_resumed(env, capsys):
    repo, _ = env
    original = (repo / SRC).read_bytes()
    patches = _patches(repo); apply_patches(repo, patches, [patches[0].patch_id])
    after = (repo / SRC).read_bytes(); _ro(repo / SRC)
    try:
        assert cli.main(["undo", str(repo)]) == 2
        err = capsys.readouterr().err
        assert "Undo stopped: could not restore src/checkout.js" in err and "Traceback" not in err
        assert "Not restored: src/checkout.js" in err and str(repo) not in err
        assert (repo / SRC).read_bytes() == after and _tmps(repo) == []
        stamps = list((repo / ".referee" / "backups").iterdir())
        assert len(stamps) == 1 and not stamps[0].name.endswith(".undone")             # backup kept
    finally:
        _ro(repo / SRC, False)
    undo_last(repo)                                                                     # resumable
    assert (repo / SRC).read_bytes() == original

@windows_readonly
def test_multi_file_undo_reports_exactly_what_was_restored(tmp_path):
    d = tmp_path / "r"; shutil.copytree(FX / "broken_variation_key", d)
    (d / "src/checkout.js").write_text((FX / "broken_event_name/src/checkout.js").read_text())
    originals = {f: (d / f).read_bytes() for f in ("setup_experiment.sh", "src/checkout.js")}
    patches = build_patches(scan(d, M)); apply_patches(d, patches, [p.patch_id for p in patches])
    order = [m["file"] for m in json.loads(next((d / ".referee/backups").iterdir()).joinpath("manifest.json").read_text())["applied"]]
    first, second = order
    _ro(d / second)
    try:
        with pytest.raises(ApprovalError) as ei:
            undo_last(d)
        msg = str(ei.value)
        assert f"could not restore {second}" in msg and f"Restored: {first}." in msg and f"Not restored: {second}." in msg
        assert (d / first).read_bytes() == originals[first] and _tmps(d) == []
    finally:
        _ro(d / second, False)
    undo_last(d)
    assert {f: (d / f).read_bytes() for f in originals} == originals

@windows_readonly
def test_incomplete_rollback_names_files_left_patched_and_keeps_backup(tmp_path, monkeypatch):
    """Before 1.3: an OSError while restoring during rollback escaped as a raw PermissionError traceback."""
    d = tmp_path / "r"; shutil.copytree(FX / "broken_variation_key", d)
    (d / "src/checkout.js").write_text((FX / "broken_event_name/src/checkout.js").read_text())
    patches = build_patches(scan(d, M))
    ordered = sorted(patches, key=lambda p: p.patch_id); first = ordered[0].file
    originals = {p.file: (d / p.file).read_bytes() for p in patches}
    n = {"c": 0}
    def flaky(real, a, b):
        n["c"] += 1
        if n["c"] == 2:
            _ro(d / first)            # the already-patched file cannot be restored
            raise OSError(28, "No space left on device")
        return real(a, b)
    hook_final_replace(monkeypatch, flaky)
    try:
        with pytest.raises(ApprovalError) as ei:
            apply_patches(d, patches, [p.patch_id for p in patches])
    finally:
        monkeypatch.undo(); _ro(d / first, False)
    msg = str(ei.value)
    assert "rollback is incomplete" in msg and f"Files left patched: {first}" in msg and "all changes were rolled back" not in msg
    assert _tmps(d) == []
    stamp = next((d / ".referee" / "backups").iterdir())
    assert not stamp.name.endswith(".undone")
    undo_last(d)                                                        # the kept backup recovers everything
    assert {f: (d / f).read_bytes() for f in originals} == originals


def test_apply_when_target_became_non_utf8_after_scan_is_refused_cleanly(env):
    """Before: the staleness check decoded the file and crashed with UnicodeDecodeError (traceback, exit 1)."""
    repo, _ = env
    patches = _patches(repo)
    edited = (repo / SRC).read_bytes() + b"// caf\xe9\n"
    (repo / SRC).write_bytes(edited)
    with pytest.raises(ApprovalError, match="changed since the scan"):
        apply_patches(repo, patches, [patches[0].patch_id])
    assert (repo / SRC).read_bytes() == edited and not (repo / ".referee").exists()

def test_undo_when_target_became_non_utf8_is_refused_cleanly(env, capsys):
    repo, _ = env
    patches = _patches(repo); apply_patches(repo, patches, [patches[0].patch_id])
    (repo / SRC).write_bytes(b"// caf\xe9\n")
    assert cli.main(["undo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "edited after REFEREE's change" in err and "Traceback" not in err
    assert (repo / SRC).read_bytes() == b"// caf\xe9\n"

def test_utf8_hash_is_unchanged_by_the_byte_based_check(env):
    """The byte hash must equal the original text-based hash for valid UTF-8 (incl. CRLF and BOM), or every
    existing backup/patch would look stale."""
    repo, _ = env
    for raw in (b"a\r\nb\n", b"\xef\xbb\xbfx = 1\n", "caf\u00e9 \u2713\n".encode("utf-8")):
        (repo / "probe.js").write_bytes(raw)
        with open(repo / "probe.js", encoding="utf-8", newline="") as fh:
            assert approval._file_sha(repo / "probe.js") == approval.sha256(fh.read())

@pytest.mark.parametrize("rel", ["C:src/checkout.js", "c:src\\checkout.js", "Z:src/checkout.js", "\\\\srv\\share\\x.js",
                                 "//srv/share/x.js", "/src/checkout.js", "src\\..\\..\\x.js", "C:/abs.js"])
def test_drive_relative_and_anchored_paths_are_refused(env, rel):
    """Before: `C:src/checkout.js` (same drive as the repo) was accepted from a manifest; other drives failed only
    by accident. Any drive, UNC or root anchor is now refused explicitly, on every platform."""
    repo, _ = env
    with pytest.raises(ApprovalError, match="Unsafe patch path"):
        approval._safe_target(repo.resolve(), rel)

def test_undo_refuses_drive_relative_manifest_entry(env):
    repo, _ = env
    patches = _patches(repo); apply_patches(repo, patches, [patches[0].patch_id])
    after = (repo / SRC).read_bytes()
    stamp = next((repo / ".referee" / "backups").iterdir()); mf = stamp / "manifest.json"
    m = json.loads(mf.read_text()); m["applied"][0]["file"] = Path(repo).drive + "src/checkout.js"
    mf.write_text(json.dumps(m))
    with pytest.raises(ApprovalError, match="Unsafe patch path"):
        undo_last(repo)
    assert (repo / SRC).read_bytes() == after


def test_undo_with_missing_manifest_is_a_clean_error(env):
    repo, _ = env
    (repo / ".referee" / "backups" / "20300101T000000000000Z").mkdir(parents=True)
    with pytest.raises(ApprovalError, match="no manifest"):
        undo_last(repo)


# ======================= C. CLI: no false success =======================
def test_cli_fix_apply_into_junction_reports_error_not_success(env, monkeypatch, capsys):
    repo, outside = env
    make_junction(repo / ".referee", outside)
    out_before, src_before = snapshot(outside), (repo / SRC).read_bytes()
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    # the human approves every patch; the real apply_patches then has to refuse the redirected backup folder
    monkeypatch.setattr(cli, "interactive_review", lambda patches: [p.patch_id for p in patches])
    code = cli.main(["fix", str(repo), "--metric-event", "checkout_completed", "--apply"])
    out = capsys.readouterr()
    assert code == 2 and "Applied" not in out.out and "junction" in out.err
    assert snapshot(outside) == out_before and (repo / SRC).read_bytes() == src_before

def test_cli_undo_through_junction_reports_error(env, capsys):
    repo, outside = env
    _plant_outside_backup(repo, outside)
    make_junction(repo / ".referee", outside)
    src_before, out_before = (repo / SRC).read_bytes(), snapshot(outside)
    assert cli.main(["undo", str(repo)]) == 2
    out = capsys.readouterr()
    assert "Restored" not in out.out and (repo / SRC).read_bytes() == src_before
    assert snapshot(outside) == out_before
