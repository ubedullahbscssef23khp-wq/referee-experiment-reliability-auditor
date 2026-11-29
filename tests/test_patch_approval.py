import shutil
from pathlib import Path
import pytest
from referee.approval import ApprovalError, apply_patches, interactive_review, undo_last
from referee.models import Status as S
from referee.patches import build_patches
from referee.scanner import scan

FX = Path(__file__).parent.parent / "fixtures"
M = ["checkout_completed"]


@pytest.fixture
def repo(tmp_path):
    def _copy(name):
        dst = tmp_path / name
        shutil.copytree(FX / name, dst)
        return dst
    return _copy


def test_dry_run_changes_nothing(repo):
    d = repo("broken_event_name")
    before = (d / "src/checkout.js").read_text()
    patches = build_patches(scan(d, M))
    assert patches and "Checkout_Completed" in patches[0].diff
    assert (d / "src/checkout.js").read_text() == before

def test_apply_requires_approval(repo):
    d = repo("broken_event_name")
    with pytest.raises(ApprovalError):
        apply_patches(d, build_patches(scan(d, M)), [])

def test_apply_fixes_event_then_rescan_clean(repo):
    d = repo("broken_event_name")
    patches = build_patches(scan(d, M))
    apply_patches(d, patches, [patches[0].patch_id])
    assert not scan(d, M).with_status(S.FAIL)

def test_missing_key_patch_handles_continuation(repo):
    d = repo("broken_variation_key")
    patches = build_patches(scan(d, M))
    apply_patches(d, patches, [p.patch_id for p in patches])
    text = (d / "setup_experiment.sh").read_text()
    assert "--key green_button \\" in text
    assert not scan(d, M).with_status(S.FAIL)

def test_flush_patch_inserted_before_exit_keeps_indent(repo):
    d = repo("broken_identity_flush")
    patches = build_patches(scan(d, M))
    assert any("flagsmith.close()" in p.diff for p in patches)
    apply_patches(d, patches, [p.patch_id for p in patches])
    lines = (d / "scripts/simulate.js").read_text().splitlines()
    i = next(n for n, l in enumerate(lines) if "process.exit" in l)
    assert lines[i - 1] == "  await flagsmith.close();"
    # the random-identity defect is not auto-fixable and must remain reported
    assert {x.rule_id for x in scan(d, M).with_status(S.FAIL)} == {"RF005"}

def test_undo_restores_original(repo):
    d = repo("broken_event_name")
    before = (d / "src/checkout.js").read_text()
    patches = build_patches(scan(d, M))
    apply_patches(d, patches, [patches[0].patch_id])
    undo_last(d)
    assert (d / "src/checkout.js").read_text() == before

def test_stale_file_is_refused_and_nothing_written(repo):
    d = repo("broken_event_name")
    patches = build_patches(scan(d, M))
    f = d / "src/checkout.js"
    f.write_text(f.read_text() + "\n// edited\n")
    with pytest.raises(ApprovalError):
        apply_patches(d, patches, [patches[0].patch_id])
    assert "Checkout_Completed" in f.read_text()

def test_undo_refuses_if_edited_afterwards(repo):
    d = repo("broken_event_name")
    patches = build_patches(scan(d, M))
    apply_patches(d, patches, [patches[0].patch_id])
    f = d / "src/checkout.js"
    f.write_text(f.read_text() + "\n// mine\n")
    with pytest.raises(ApprovalError):
        undo_last(d)

def test_interactive_review_only_y_approves(repo):
    d = repo("broken_event_name")
    patches = build_patches(scan(d, M))
    assert interactive_review(patches, ask=lambda _: "y", out=lambda _: None) == [patches[0].patch_id]
    assert interactive_review(patches, ask=lambda _: "", out=lambda _: None) == []
    assert interactive_review(patches, ask=lambda _: "yes please", out=lambda _: None) == []
