"""Phase 1.5: integrity of apply and undo under concurrent modification and backup corruption.

Deterministic hooks inject the concurrent action at an exact point (no timing races). Findings reproduced before the
fix: P15-01 an edit after the stale-approval check was overwritten (backup read later than the check); P15-02 an edit
after the backup was lost entirely while apply reported success; P15-03 undo restored a modified backup and reported
success; P15-04 a target path through an in-repository junction passed validation (refused only at write time)."""
import os
import shutil
from pathlib import Path

import pytest

from conftest import make_junction
from referee import approval
from referee.approval import ApprovalError, apply_patches, undo_last
from referee.models import Patch
from referee.patches import build_patches, sha256
from referee.scanner import scan

FX = Path(__file__).parent.parent / "fixtures"
SRC = "src/checkout.js"
EDIT = "// USER EDIT\n"


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "repo"
    shutil.copytree(FX / "broken_event_name", d)
    return d


def _patches(repo):
    return build_patches(scan(repo, ["checkout_completed"]))


def _edit(repo):
    p = repo / SRC
    p.write_text(p.read_text(encoding="utf-8") + EDIT, encoding="utf-8")


def test_edit_between_approval_check_and_backup_is_refused_not_overwritten(repo, monkeypatch):
    """P15-01: the bytes backed up are the bytes verified against the approved fingerprint."""
    patches = _patches(repo)
    real = approval._ensure_tree

    def edit_then_continue(root, base, parts):  # runs after the check, just before the backup is read
        _edit(repo)
        return real(root, base, parts)
    monkeypatch.setattr(approval, "_ensure_tree", edit_then_continue)
    with pytest.raises(ApprovalError, match="changed since the scan"):
        apply_patches(repo, patches, [patches[0].patch_id])
    assert (repo / SRC).read_text(encoding="utf-8").endswith(EDIT)  # the user's edit survives
    assert not any((repo / ".referee" / "backups").iterdir())          # no partial backup


def test_edit_after_backup_before_replace_is_refused_not_lost(repo, monkeypatch):
    """P15-02: the target is re-checked (directories pinned) immediately before it is replaced."""
    patches = _patches(repo)
    real = approval._atomic_write

    def edit_then_write(target, content, root=None, expected_sha=None):
        _edit(repo)
        return real(target, content, root, expected_sha)
    monkeypatch.setattr(approval, "_atomic_write", edit_then_write)
    with pytest.raises(ApprovalError, match="changed while REFEREE was applying"):
        apply_patches(repo, patches, [patches[0].patch_id])
    text = (repo / SRC).read_text(encoding="utf-8")
    assert text.endswith(EDIT) and "Checkout_Completed" in text  # edit kept, patch not applied
    assert not [p for p in (repo / "src").iterdir() if p.name.startswith(".referee-")]  # no temp left behind


def test_edit_to_an_earlier_file_is_not_lost_when_a_later_file_fails(tmp_path, monkeypatch):
    """With two targets, a concurrent edit to the second makes the whole apply roll back the first."""
    d = tmp_path / "r"
    shutil.copytree(FX / "broken_variation_key", d)
    (d / "src/checkout.js").write_text((FX / "broken_event_name/src/checkout.js").read_text())
    patches = build_patches(scan(d, ["checkout_completed"]))
    assert len(patches) == 2
    originals = {p.file: (d / p.file).read_bytes() for p in patches}
    real, calls = approval._atomic_write, []

    def edit_second(target, content, root=None, expected_sha=None):
        calls.append(target)
        if len(calls) == 2:
            target.write_text(target.read_text() + "# EDIT\n")
        return real(target, content, root, expected_sha)
    monkeypatch.setattr(approval, "_atomic_write", edit_second)
    with pytest.raises(ApprovalError, match="rolled back"):
        apply_patches(d, patches, [p.patch_id for p in patches])
    first, second = (Path(c).relative_to(d).as_posix() for c in calls)
    assert (d / first).read_bytes() == originals[first]                 # rolled back
    assert (d / second).read_text().endswith("# EDIT\n")                # the edit survives


def test_rollback_does_not_overwrite_an_edit_made_after_referee_wrote_the_file(tmp_path, monkeypatch):
    """P15-06: when a later write fails, an already-patched file that the user edited meanwhile is left as edited
    and reported, instead of being silently replaced by the backup."""
    d = tmp_path / "r"
    shutil.copytree(FX / "broken_variation_key", d)
    (d / "src/checkout.js").write_text((FX / "broken_event_name/src/checkout.js").read_text())
    patches = build_patches(scan(d, ["checkout_completed"]))
    real, calls = approval._atomic_write, []

    def edit_first_then_fail_second(target, content, root=None, expected_sha=None):
        calls.append(Path(target).relative_to(d).as_posix())
        if len(calls) == 2:
            first = d / calls[0]
            first.write_text(first.read_text() + "# USER EDIT AFTER PATCH\n")
            raise OSError("disk full")
        return real(target, content, root, expected_sha)
    monkeypatch.setattr(approval, "_atomic_write", edit_first_then_fail_second)
    with pytest.raises(ApprovalError) as e:
        apply_patches(d, patches, [p.patch_id for p in patches])
    assert (d / calls[0]).read_text().endswith("# USER EDIT AFTER PATCH\n")   # the edit survives
    assert calls[0] in str(e.value) and "not rolled back" in str(e.value).lower()  # and it is reported
    stamp = next((d / ".referee" / "backups").iterdir())
    assert not stamp.name.endswith(".undone")                                   # backup kept for undo --force
    assert undo_last(d, force=True) and (d / calls[0]).read_text() == (FX / "broken_variation_key" / calls[0]).read_text()


# --- Phase 1.6 Batch B: the window immediately before replacement (Windows) ------------------------------------------
win_only = pytest.mark.skipif(os.name != "nt", reason="write-denying guard + POSIX-semantics rename are Windows-only")


def _writer_at_final_step(monkeypatch, target_name, log):
    """A concurrent in-place writer that strikes at REFEREE's final replacement step (os.replace in the Phase 1.5
    code, the POSIX-semantics rename in Phase 1.6). Its failure is its own: it never raises into REFEREE."""
    def wrap(real):
        def hooked(src, dst, *a, **kw):
            if Path(dst).name == target_name and not log:
                try:
                    with open(dst, "a", encoding="utf-8") as fh:
                        fh.write(EDIT)
                    log.append("written")
                except OSError:
                    log.append("blocked")
            return real(src, dst, *a, **kw)
        return hooked
    monkeypatch.setattr(approval.os, "replace", wrap(os.replace))
    if hasattr(approval, "_posix_rename"):
        monkeypatch.setattr(approval, "_posix_rename", wrap(approval._posix_rename))


@win_only
def test_writer_at_the_final_replacement_step_is_blocked_during_apply(repo, monkeypatch):
    """P15-02 residual: in Phase 1.5 an in-place write between the last check and os.replace was silently lost."""
    patches = _patches(repo)
    log = []
    _writer_at_final_step(monkeypatch, "checkout.js", log)
    apply_patches(repo, patches, [patches[0].patch_id])
    assert log == ["blocked"], log  # the writer got an error instead of having its edit discarded
    assert EDIT not in (repo / SRC).read_text() and "Checkout_Completed" not in (repo / SRC).read_text()


@win_only
def test_writer_at_the_final_replacement_step_is_blocked_during_undo(repo, monkeypatch):
    patches = _patches(repo)
    original = (repo / SRC).read_bytes()
    apply_patches(repo, patches, [patches[0].patch_id])
    log = []
    _writer_at_final_step(monkeypatch, "checkout.js", log)
    undo_last(repo)
    assert log == ["blocked"] and (repo / SRC).read_bytes() == original


@win_only
def test_target_open_for_writing_elsewhere_is_refused_not_overwritten(repo):
    patches = _patches(repo)
    before = (repo / SRC).read_bytes()
    with open(repo / SRC, "r+b"):  # another program holds the file open for writing
        with pytest.raises(ApprovalError, match="open for writing"):
            apply_patches(repo, patches, [patches[0].patch_id])
    assert (repo / SRC).read_bytes() == before


@win_only
def test_target_replaced_by_another_file_before_the_rename_is_refused(repo, monkeypatch):
    """Identity check: a delete-and-recreate after the fingerprint read is caught; the new file is kept."""
    patches = _patches(repo)
    real = approval._sha_fd

    def swap_after_read(fd):
        digest = real(fd)
        os.remove(repo / SRC)                        # allowed: the guard shares delete (POSIX delete semantics)
        (repo / SRC).write_text("// NEW FILE BY ANOTHER PROGRAM\n")
        return digest
    monkeypatch.setattr(approval, "_sha_fd", swap_after_read)
    with pytest.raises(ApprovalError, match="changed while REFEREE was applying"):
        apply_patches(repo, patches, [patches[0].patch_id])
    assert (repo / SRC).read_text() == "// NEW FILE BY ANOTHER PROGRAM\n"


@win_only
def test_unsupported_volume_falls_back_to_check_and_replace(repo, monkeypatch):
    def unsupported(src, dst):
        raise OSError(None, "The parameter is incorrect", None, 87)
    monkeypatch.setattr(approval, "_posix_rename", unsupported)
    patches = _patches(repo)
    assert apply_patches(repo, patches, [patches[0].patch_id]) == [SRC]


def test_unchanged_apply_still_succeeds(repo):
    patches = _patches(repo)
    assert apply_patches(repo, patches, [patches[0].patch_id]) == [SRC]
    assert "Checkout_Completed" not in (repo / SRC).read_text()


@pytest.mark.parametrize("force", [False, True], ids=["default", "force"])
def test_undo_refuses_a_backup_that_does_not_match_the_recorded_original(repo, force):
    """P15-03: --force overrides 'edited after REFEREE's change', never a corrupt backup."""
    patches = _patches(repo)
    apply_patches(repo, patches, [patches[0].patch_id])
    patched = (repo / SRC).read_bytes()
    stamp = next((repo / ".referee" / "backups").iterdir())
    (stamp / "files" / SRC).write_text("// TAMPERED BACKUP\n")
    with pytest.raises(ApprovalError, match="does not match the original"):
        undo_last(repo, force=force)
    assert (repo / SRC).read_bytes() == patched and stamp.exists()  # nothing restored; backup kept


def test_undo_with_an_intact_backup_still_restores(repo):
    patches = _patches(repo)
    original = (repo / SRC).read_bytes()
    apply_patches(repo, patches, [patches[0].patch_id])
    assert undo_last(repo) == [SRC] and (repo / SRC).read_bytes() == original


def test_target_through_an_in_repository_junction_is_refused_before_any_backup(repo):
    """P15-04: refused by validation, so no backup folder is created and rolled back."""
    shutil.move(str(repo / "src"), str(repo / "real_src"))
    make_junction(repo / "src", repo / "real_src")
    orig = (repo / "real_src" / "checkout.js").read_text()
    p = Patch(patch_id="j1", file=SRC, rule_ids=["RF003"], description="d", original_sha256=sha256(orig),
              new_content=orig.replace("Checkout_Completed", "checkout_completed"), diff="")
    try:
        with pytest.raises(ApprovalError, match="junction"):
            apply_patches(repo, [p], ["j1"])
        assert (repo / "real_src" / "checkout.js").read_text() == orig
        assert not (repo / ".referee").exists()
    finally:
        os.rmdir(repo / "src")  # unlink the junction itself
