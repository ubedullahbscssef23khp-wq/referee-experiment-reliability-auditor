"""Flagsmith snapshot input and the end-to-end Track 02 workflow (sprint).

Snapshot mode reads Flagsmith CLI output from files. These tests prove that it:
- starts no process and opens no socket;
- validates the files as strictly as live responses;
- never calls them "live";
- fails closed on missing, malformed, oversized, redirected or error data.

The workflow tests drive the real approval path (a scripted terminal), the rescan, the report, and undo."""
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import referee.adapter as adapter_mod
from referee import cli
from referee.live import MAX_RESPONSE_BYTES
from conftest import make_junction

DEMO = Path(__file__).parent.parent / "demo"
BROKEN, FIXED = "trackEvent('Order_Completed')", "trackEvent('order_completed')"


class TtyInput(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture(autouse=True)
def no_process(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("snapshot mode must never start a process")
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(adapter_mod, "default_runner", boom)


@pytest.fixture
def demo(tmp_path):
    shop, snap = tmp_path / "shop", tmp_path / "snap"
    shutil.copytree(DEMO / "shop", shop)
    shutil.copytree(DEMO / "flagsmith-snapshot", snap)
    return shop, snap


def run(capsys, *argv):
    rc = cli.main(["experiment", *map(str, argv)])
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def edit(snap, name, fn):
    p = snap / name
    p.write_text(json.dumps(fn(json.loads(p.read_text(encoding="utf-8")))), encoding="utf-8")


# --- the snapshot drives the audit ---------------------------------------------------------------
def test_snapshot_audit_uses_flagsmith_configuration(capsys, demo):
    shop, snap = demo
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "FINAL VERDICT: INVALID" in out
    # the expected event comes from the Flagsmith metric definition, not from a command-line argument
    assert "metric 5001 'Order completed' counts event 'order_completed'" in out
    assert "[FAIL   ] RF003 Event name case mismatch  src/checkout.js:14" in out
    assert "LF001 Reads the snapshot experiment flag" in out and "<snapshot>" in out
    assert "Verified live" not in out and "<live>" not in out          # recorded data is never called live
    assert "SYNTHETIC DEMO DATA" in out and "sent no network request" in out
    assert "Dry run: nothing was changed" in out
    assert BROKEN in (shop / "src" / "checkout.js").read_text()      # dry run changes nothing
    assert not (shop / ".referee").exists()


def test_snapshot_json_output_records_source(capsys, demo):
    shop, snap = demo
    rc, out, _ = run(capsys, shop, "--snapshot", snap, "--json")
    data = json.loads(out)
    assert rc == 1 and data["flagsmith_source"] == "snapshot" and data["snapshot"]["synthetic"] is True
    assert {i["provenance"] for i in data["items"]} >= {"snapshot"} and "live" not in {i["provenance"] for i in data["items"]}


def test_changing_the_flagsmith_metric_changes_the_finding(capsys, demo):
    """Flagsmith is not decorative: the same code passes RF003 when the metric's event matches it."""
    shop, snap = demo
    edit(snap, "metric-5001.json", lambda m: {**m, "definition": {"event": "Order_Completed", "version": 1}})
    rc, out, _ = run(capsys, shop, "--snapshot", snap)
    assert rc == 0 and "RF003 Event name case mismatch" not in out and "FINAL VERDICT: KEEP RUNNING" in out


def test_variation_value_mismatch_is_found_from_snapshot(capsys, demo):
    shop, snap = demo
    edit(snap, "feature.json", lambda f: {**f, "multivariate_options": [
        {**f["multivariate_options"][0], "string_value": "buy_now", "key": "buy_now"}]})
    rc, out, _ = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "LF002 Variation value not in snapshot configuration" in out


# --- fail closed: missing, malformed, hostile snapshot data ----------------------------------------
def test_missing_experiment_prints_capture_command_and_no_verdict(capsys, demo):
    shop, snap = demo
    (snap / "experiment.json").unlink()
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "FINAL VERDICT" not in out and "No verdict produced" in err
    assert 'flagsmith api "api/v1/environments/$FLAGSMITH_ENVIRONMENT/experiments/2001/" -X GET' in err
    assert "--api-url https://api.flagsmith.com --no-input" in err


def test_missing_feature_and_metric_list_all_required_commands(capsys, demo):
    shop, snap = demo
    (snap / "feature.json").unlink(); (snap / "metric-5001.json").unlink(); (snap / "warehouse-connections.json").unlink()
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "FINAL VERDICT" not in out
    assert "api/v1/projects/1001/features/3001/" in err and "experiment-metrics/5001/" in err
    assert "warehouse-connections/" in err and "(optional: warehouse status)" in err


def test_missing_warehouse_is_unknown_not_pass(capsys, demo):
    shop, snap = demo
    (snap / "warehouse-connections.json").unlink()
    rc, out, _ = run(capsys, shop, "--snapshot", snap, "--json")
    lf110 = [i["finding"] for i in json.loads(out)["items"] if i["finding"]["rule_id"] == "LF110"]
    assert [x["status"] for x in lf110] == ["UNKNOWN"]


@pytest.mark.parametrize("name,content,kind", [
    pytest.param("experiment.json", b"{not json", "invalid_json", id="invalid-json"),
    pytest.param("experiment.json", b'{"detail": "Not found."}', "schema", id="cli-error-body"),
    pytest.param("experiment.json", b"[" * 100_000 + b"]" * 100_000, "invalid_json", id="deep-nesting"),
    pytest.param("feature.json", b'{"id": "3001"}', "schema", id="string-id-not-coerced"),
    pytest.param("metric-5001.json", b'{"id": 5001}', "schema", id="incomplete-metric"),
])
def test_malformed_snapshot_files_fail_closed(capsys, demo, name, content, kind):
    shop, snap = demo
    (snap / name).write_bytes(content)
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and f"({kind})" in err and "FINAL VERDICT" not in out


def test_oversized_snapshot_file_is_refused(capsys, demo):
    shop, snap = demo
    (snap / "experiment.json").write_bytes(b" " * (MAX_RESPONSE_BYTES + 1))
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "(too_large)" in err


def test_error_detail_is_redacted(capsys, demo):
    shop, snap = demo
    secret = "ser.SyntheticLeak0123456789abc"
    (snap / "experiment.json").write_text(json.dumps({"detail": f"Invalid key {secret}"}), encoding="utf-8")
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and secret not in out + err


def test_metric_id_must_be_an_integer_so_no_path_can_be_injected(capsys, demo):
    shop, snap = demo
    edit(snap, "experiment.json", lambda e: {**e, "metrics": [{**e["metrics"][0], "metric": "../../outside"}]})
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "(schema)" in err


def test_powershell_utf16_capture_is_accepted(capsys, demo):
    """Windows PowerShell 5.1 writes `>` redirections as UTF-16 LE with a BOM."""
    shop, snap = demo
    p = snap / "experiment.json"
    p.write_bytes(p.read_text(encoding="utf-8").encode("utf-16"))
    rc, out, _ = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "FINAL VERDICT: INVALID" in out


def test_hard_linked_snapshot_file_is_not_read(capsys, demo, tmp_path):
    shop, snap = demo
    outside = tmp_path / "elsewhere.json"
    os.replace(snap / "feature.json", outside)
    os.link(outside, snap / "feature.json")
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "(isolation)" in err and "hard-linked" in err


def test_snapshot_directory_junction_is_refused(capsys, demo, tmp_path):
    shop, snap = demo
    link = tmp_path / "snap-link"
    make_junction(link, snap)
    rc, out, err = run(capsys, shop, "--snapshot", link)
    assert rc == 1 and "UNUSABLE (isolation)" in err


@pytest.mark.parametrize("extra,msg", [
    pytest.param(["--experiment-id", "9999"], "does not match the snapshot", id="experiment-mismatch"),
    pytest.param(["--project", "7"], "does not match the snapshot", id="project-mismatch"),
    pytest.param(["--environment", "anything"], "not used with --snapshot", id="environment-key-not-wanted"),
])
def test_conflicting_arguments_are_usage_errors(capsys, demo, extra, msg):
    shop, snap = demo
    rc, _, err = run(capsys, shop, "--snapshot", snap, *extra)
    assert rc == 2 and msg in err


def test_manifest_types_are_strict(capsys, demo):
    shop, snap = demo
    edit(snap, "snapshot.json", lambda m: {**m, "experiment": True})
    rc, _, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "UNUSABLE (schema)" in err


def test_snapshot_inside_the_audited_repository_is_refused(capsys, demo):
    shop, snap = demo
    shutil.copytree(snap, shop / "snap")
    rc, _, err = run(capsys, shop, "--snapshot", shop / "snap")
    assert rc == 2 and "outside the audited repository" in err


def test_without_snapshot_live_mode_stays_disabled(capsys, demo):
    shop, _ = demo
    rc, out, err = run(capsys, shop, "--experiment-id", "2001", "--project", "1001")
    assert rc == 2 and "LIVE MODE DISABLED" in err and "--snapshot" in err


# --- the complete journey: approval, apply, rescan, report, undo -------------------------------------
def test_full_journey_approve_apply_rescan_report_undo(monkeypatch, capsys, demo, tmp_path):
    shop, snap = demo
    original = (shop / "src" / "checkout.js").read_bytes()
    report = tmp_path / "audit.md"
    monkeypatch.setattr(sys, "stdin", TtyInput("y\n"))
    rc, out, _ = run(capsys, shop, "--snapshot", snap, "--apply", "--report", report)
    assert "HUMAN APPROVAL REQUIRED" in out and "Apply patch" in out
    assert FIXED in (shop / "src" / "checkout.js").read_text() and "Applied: src/checkout.js" in out
    assert "Verdict: INVALID -> KEEP RUNNING" in out and "FAIL findings: 1 -> 0" in out
    assert "resolved : RF003 Event name case mismatch" in out
    assert rc == 0  # the exit code describes the code after the approved change
    md = report.read_text(encoding="utf-8")
    for needle in ("# REFEREE audit report", "## Verdict: KEEP RUNNING", "Before the approved change: **INVALID**",
                   "Synthetic demo data", "Status: **applied**", "flagsmith id 6001: `connected`",
                   "Verdict after: **KEEP RUNNING**", "resolved: FAIL RF003", "does not compute experiment statistics"):
        assert needle in md, needle
    assert cli.main(["undo", str(shop)]) == 0
    assert (shop / "src" / "checkout.js").read_bytes() == original


def test_denied_approval_changes_nothing_and_is_reported(monkeypatch, capsys, demo, tmp_path):
    shop, snap = demo
    before = (shop / "src" / "checkout.js").read_bytes()
    report = tmp_path / "denied.md"
    monkeypatch.setattr(sys, "stdin", TtyInput("n\n"))
    rc, out, _ = run(capsys, shop, "--snapshot", snap, "--apply", "--report", report)
    assert rc == 1 and "rejected." in out and "Nothing approved" in out and "RESCAN" not in out
    assert (shop / "src" / "checkout.js").read_bytes() == before and not (shop / ".referee").exists()
    assert "Status: **rejected**" in report.read_text(encoding="utf-8")


@pytest.mark.parametrize("stdin,rc_want", [
    pytest.param(lambda: io.StringIO("y\n"), 2, id="not-a-terminal"),
    pytest.param(lambda: TtyInput(""), 2, id="input-ended"),
    pytest.param(lambda: TtyInput("Y es\n"), 1, id="malformed-answer-rejects"),
])
def test_no_explicit_approval_means_no_change(monkeypatch, capsys, demo, stdin, rc_want):
    shop, snap = demo
    before = (shop / "src" / "checkout.js").read_bytes()
    monkeypatch.setattr(sys, "stdin", stdin())
    rc, _, _ = run(capsys, shop, "--snapshot", snap, "--apply")
    assert rc == rc_want and (shop / "src" / "checkout.js").read_bytes() == before


def test_repeated_apply_offers_nothing_once_fixed(monkeypatch, capsys, demo):
    shop, snap = demo
    monkeypatch.setattr(sys, "stdin", TtyInput("y\n"))
    assert run(capsys, shop, "--snapshot", snap, "--apply")[0] == 0
    fixed = (shop / "src" / "checkout.js").read_bytes()
    monkeypatch.setattr(sys, "stdin", TtyInput("y\n"))
    rc, out, _ = run(capsys, shop, "--snapshot", snap, "--apply")
    assert rc == 0 and "PROPOSED CORRECTIONS" not in out and "Apply patch" not in out
    assert (shop / "src" / "checkout.js").read_bytes() == fixed


@pytest.mark.parametrize("where", ["exists", "inside-repo", "not-markdown"])
def test_report_is_never_overwritten_or_placed_in_the_repo(capsys, demo, tmp_path, where):
    shop, snap = demo
    target = {"exists": tmp_path / "old.md", "inside-repo": shop / "audit.md", "not-markdown": tmp_path / "a.txt"}[where]
    if where == "exists":
        target.write_text("keep me", encoding="utf-8")
    rc, _, err = run(capsys, shop, "--snapshot", snap, "--report", target)
    assert rc == 2
    if where == "exists":
        assert target.read_text(encoding="utf-8") == "keep me"
    else:
        assert not target.exists()


def test_fix_apply_rescans_the_result(monkeypatch, capsys, tmp_path):
    shop = tmp_path / "shop"
    shutil.copytree(DEMO / "shop", shop)
    monkeypatch.setattr(sys, "stdin", TtyInput("y\n"))
    rc = cli.main(["fix", str(shop), "--metric-event", "order_completed", "--apply"])
    out = capsys.readouterr().out
    assert rc == 0 and "RESCAN AFTER APPLY" in out and "FAIL findings: 1 -> 0" in out


# --- competition completion pass: regression tests for defects found in review -----------------------
def test_file_swapped_after_check_is_not_read(capsys, demo, tmp_path, monkeypatch):
    """D2: the file that was checked must be the file that is read (a swap between lstat and open is refused)."""
    import referee.snapshot as snap_mod
    shop, snap = demo
    decoy = tmp_path / "decoy.json"
    decoy.write_text("{}", encoding="utf-8")
    real_lstat = snap_mod.os.lstat

    def lstat(p, *a, **k):  # the check sees a different (benign) regular file than the one opened
        return real_lstat(decoy) if str(p).endswith("feature.json") else real_lstat(p, *a, **k)
    monkeypatch.setattr(snap_mod.os, "lstat", lstat)
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "(isolation)" in err and "changed while it was being read" in err


def test_json_output_stays_valid_with_report(capsys, demo, tmp_path):
    """D1: with --json --report, stdout must remain a single JSON document."""
    shop, snap = demo
    rc, out, err = run(capsys, shop, "--snapshot", snap, "--json", "--report", tmp_path / "r.md")
    assert rc == 1 and json.loads(out)["flagsmith_source"] == "snapshot" and "Report written" in err


@pytest.mark.parametrize("edits,rc_want,verdict,open_items", [
    pytest.param({}, 1, "INVALID", ["RF003:FAIL"], id="baseline"),
    pytest.param({"experiment.json": lambda e: {**e, "unexpected": {"x": 1}, "owners": ["someone"]},
                  "feature.json": lambda f: {**f, "tags": [1], "owners": [{"email": "a@example.invalid"}]}},
                 1, "INVALID", ["RF003:FAIL"], id="extra-fields-ignored"),
    pytest.param({"experiment.json": lambda e: {**e, "hypothesis": "other", "updated_at": "2026-02-02T00:00:00Z"},
                  "warehouse-connections.json": lambda w: [{**w[0], "total_events_received": 9}]},
                 1, "INVALID", ["RF003:FAIL"], id="irrelevant-change-no-new-finding"),
    pytest.param({"metric-5001.json": lambda m: {**m, "definition": {"version": 1}}},
                 0, "KEEP RUNNING", ["LF106:UNKNOWN", "RF003:UNKNOWN"], id="metric-without-event-is-unknown"),
    pytest.param({"feature.json": lambda f: {**f, "multivariate_options": f["multivariate_options"] * 2}},
                 1, "INVALID", ["LF103:FAIL", "RF002:UNKNOWN", "RF003:FAIL"], id="duplicate-variation-keys"),
    pytest.param({"warehouse-connections.json": lambda w: [{**w[0], "status": "errored"}]},
                 1, "INVALID", ["LF110:FAIL", "RF003:FAIL"], id="warehouse-errored"),
])
def test_snapshot_variants(capsys, demo, edits, rc_want, verdict, open_items):
    shop, snap = demo
    for name, fn in edits.items():
        edit(snap, name, fn)
    rc, out, _ = run(capsys, shop, "--snapshot", snap, "--json")
    d = json.loads(out)
    got = sorted(f"{i['finding']['rule_id']}:{i['finding']['status']}" for i in d["items"] if i["finding"]["status"] != "PASS")
    assert (rc, d["verdict"]["verdict"], got) == (rc_want, verdict, open_items)
    if verdict == "KEEP RUNNING" and any(x.endswith("UNKNOWN") for x in got):
        assert d["verdict"]["evidence_basis"] == "incomplete"


@pytest.mark.parametrize("edits,msg", [
    pytest.param({"feature.json": lambda f: {**f, "id": 3002}}, "feature id mismatch", id="feature-id-mismatch"),
    pytest.param({"feature.json": lambda f: {**f, "project": 1002}}, "belongs to project 1002", id="feature-other-project"),
    pytest.param({"metric-5001.json": lambda m: {**m, "id": 5002}}, "metric id mismatch", id="metric-id-mismatch"),
    pytest.param({"experiment.json": lambda e: {**e, "status": "archived"}}, "documented schema", id="unknown-status"),
    pytest.param({"experiment.json": lambda e: {**e, "id": 2002}}, "returned 2002", id="experiment-id-mismatch"),
])
def test_inconsistent_relationships_give_no_verdict(capsys, demo, edits, msg):
    shop, snap = demo
    for name, fn in edits.items():
        edit(snap, name, fn)
    rc, out, err = run(capsys, shop, "--snapshot", snap)
    assert rc == 1 and "(schema)" in err and msg in err and "FINAL VERDICT" not in out


def test_incomplete_evidence_is_flagged_in_text_output(capsys, demo):
    shop, snap = demo
    edit(snap, "metric-5001.json", lambda m: {**m, "definition": {"version": 1}})
    rc, out, _ = run(capsys, shop, "--snapshot", snap)
    assert "NOT A CLEAN AUDIT: 2 check(s) are UNKNOWN" in out and "evidence basis: incomplete" in out


def test_snapshot_age_is_shown(capsys, demo):
    shop, snap = demo
    _, out, _ = run(capsys, shop, "--snapshot", snap)
    assert "captured 2026-01-01T00:00:00Z (" in out and "day(s) ago" in out


def test_stale_approval_is_refused_and_user_edit_kept(monkeypatch, capsys, demo):
    """The file changes after the diff was shown and approved: the approval no longer matches, nothing is overwritten."""
    shop, snap = demo
    target = shop / "src" / "checkout.js"

    def review_then_user_edits(patches, *a, **k):
        target.write_text(target.read_text() + "\n// edited by the user meanwhile\n")
        return [p.patch_id for p in patches]
    monkeypatch.setattr(cli, "interactive_review", review_then_user_edits)
    monkeypatch.setattr(sys, "stdin", TtyInput("y\n"))
    rc, out, err = run(capsys, shop, "--snapshot", snap, "--apply")
    assert rc == 2 and "RESCAN" not in out
    text = target.read_text()
    assert "edited by the user meanwhile" in text and BROKEN in text


def test_undo_refuses_to_discard_later_user_edits(monkeypatch, capsys, demo):
    shop, snap = demo
    target = shop / "src" / "checkout.js"
    monkeypatch.setattr(sys, "stdin", TtyInput("y\n"))
    assert run(capsys, shop, "--snapshot", snap, "--apply")[0] == 0
    target.write_text(target.read_text() + "\n// later user work\n")
    capsys.readouterr()
    assert cli.main(["undo", str(shop)]) == 2
    assert "later user work" in target.read_text()
