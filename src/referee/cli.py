from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from .adapter import FlagsmithAdapter
from .approval import ApprovalError, apply_patches, interactive_review, render_preview, undo_last
from .models import FlagsmithDecision, Status, Verdict
from .patches import build_patches
from .scanner import scan
from .verdict import build_verdict

log = logging.getLogger("referee")
ICON = {Status.PASS: "PASS   ", Status.FAIL: "FAIL   ", Status.WARNING: "WARN   ", Status.UNKNOWN: "UNKNOWN"}

# Exit codes (all commands):
#   0  command succeeded and found nothing blocking
#   1  audit outcome is negative: scan found a FAIL, verdict is INVALID, adapter-check validation failed
#   2  usage, configuration or approval error (bad arguments, no TTY for --apply, refused patch, undo refused)
EXIT_OK, EXIT_AUDIT_FAILED, EXIT_USAGE = 0, 1, 2


class UsageError(Exception):
    pass


def _scan(args: argparse.Namespace):
    if not Path(args.path).is_dir():  # a mistyped path must not look like a clean audit
        raise UsageError(f"not a directory: {args.path}")
    try:
        return scan(Path(args.path), args.metric_event or [], getattr(args, "exclude", None) or [])
    except ValueError as e:  # invalid --exclude
        raise UsageError(str(e)) from e


def cmd_scan(args: argparse.Namespace) -> int:
    rep = _scan(args)
    if args.json:
        print(rep.model_dump_json(indent=2))
    else:
        print(f"REFEREE scan: {rep.root}  ({rep.files_scanned} files)\n")
        for x in rep.findings:
            loc = f"  {x.file}:{x.line}" if x.file and x.line else (f"  {x.file}" if x.file else "")
            tag = " [heuristic]" if x.heuristic else ""
            print(f"[{ICON[x.status]}] {x.rule_id} {x.title}{loc}{tag}")
            if x.status != Status.PASS:
                if x.evidence:
                    print(f"           evidence: {x.evidence}")
                print(f"           why: {x.explanation}\n           fix: {x.remediation}")
        n = {s: len(rep.with_status(s)) for s in Status}
        print(f"\nPASS {n[Status.PASS]} | FAIL {n[Status.FAIL]} | WARN {n[Status.WARNING]} | UNKNOWN {n[Status.UNKNOWN]}")
        if rep.excluded:
            print("Excluded by --exclude (not audited): " + ", ".join(rep.excluded))
    return EXIT_AUDIT_FAILED if rep.with_status(Status.FAIL) else EXIT_OK


def cmd_fix(args: argparse.Namespace) -> int:
    rep = _scan(args)
    patches = build_patches(rep)
    if not args.apply:
        print(render_preview(patches))
        print("\nDry run: nothing was changed. Re-run with --apply to review and approve each patch.")
        return 0
    rc, _, done = _review_and_apply(args, patches)
    if rc == EXIT_OK and done:  # verify the result on disk instead of assuming the patch worked
        after = _scan(args)
        _print_rescan(rep.findings, after.findings)
    return rc


def _review_and_apply(args: argparse.Namespace, patches) -> tuple[int, list[str], list[str]]:
    """Interactive, per-patch human approval (shared by `fix --apply` and `experiment --apply`).
    Returns (exit code, approved patch ids, applied files)."""
    if not sys.stdin.isatty():
        print("Refusing to apply: explicit interactive approval needs a terminal.", file=sys.stderr)
        return 2, [], []
    print("\nHUMAN APPROVAL REQUIRED: each patch is applied only if you type y (anything else rejects it).")
    try:
        approved = interactive_review(patches)
    except EOFError:  # stdin closed or redirected from NUL / /dev/null (NUL even reports isatty() on Windows)
        print("Refusing to apply: no approval was received (input ended before an answer). Nothing was changed.",
              file=sys.stderr)
        return EXIT_USAGE, [], []
    if not approved:
        print("Nothing approved; no files changed.")
        return 0, [], []
    try:
        done = apply_patches(Path(args.path), patches, approved)
    except ApprovalError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_USAGE, approved, []
    except OSError as e:  # safety net: report, never a traceback (approval.py converts the known failure paths)
        print(f"Error: filesystem error during apply ({e.strerror or type(e).__name__}); check `referee undo`.",
              file=sys.stderr)
        return EXIT_USAGE, approved, []
    print("Applied: " + ", ".join(done) + "\nUndo with: referee undo " + args.path)
    return 0, approved, done


def _print_rescan(before, after, v_before=None, v_after=None) -> None:
    from .report import rescan_delta
    d = rescan_delta(before, after)
    print("\nRESCAN AFTER APPLY (patched files re-read from disk)")
    if v_before is not None and v_after is not None:
        print(f"Verdict: {v_before.verdict.value} -> {v_after.verdict.value}   (evidence basis: {v_after.evidence_basis})")
    fails = lambda xs: sum(1 for x in xs if x.status == Status.FAIL)  # noqa: E731
    print(f"FAIL findings: {fails(before)} -> {fails(after)}")
    for label in ("resolved", "remaining", "new"):
        for x in d[label]:
            loc = f"  {x.file}:{x.line}" if x.file and x.line else (f"  {x.file}" if x.file else "")
            state = f"was {x.status.value}" if label == "resolved" else x.status.value
            print(f"  {label:9s}: {x.rule_id} {x.title}{loc}  ({state})")
    if d["new"]:
        print("  WARNING: the change introduced new open findings; review them or run `referee undo`.")
    if v_after is not None:
        if v_after.verdict == Verdict.INVALID:
            print("Next: FAIL findings remain; the experiment's data is still not trustworthy.")
        elif v_after.verdict == Verdict.KEEP_RUNNING:
            print("Next: " + ("no instrumentation defect remains. " if not v_after.unresolved else
                              "resolve or accept the open items listed above. ")
                  + "REFEREE never picks a winner: read the result in Flagsmith.")


def cmd_undo(args: argparse.Namespace) -> int:
    try:
        print("Restored: " + ", ".join(undo_last(Path(args.path), force=args.force)))
        return 0
    except ApprovalError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as e:  # safety net, as in cmd_fix
        print(f"Error: filesystem error during undo ({e.strerror or type(e).__name__}); the backup is kept.",
              file=sys.stderr)
        return EXIT_USAGE


def cmd_verdict(args: argparse.Namespace) -> int:
    rep = _scan(args)
    decision, source = None, "none"
    if args.flagsmith_decision:
        decision, source = FlagsmithDecision(args.flagsmith_decision), "user-supplied"
    v = build_verdict(rep, decision, source, args.accept or [])
    print(f"VERDICT: {v.verdict.value}\n")
    print(f"Flagsmith result : {v.flagsmith_result or 'not available'} (source: {v.flagsmith_result_source})")
    print(f"Evidence basis   : {v.evidence_basis}")
    if rep.excluded:
        print("Excluded paths   : " + ", ".join(rep.excluded) + " (not audited)")
    print("REFEREE diagnosis: " + ("; ".join(v.referee_diagnosis) or "no blocking instrumentation defects"))
    for r in v.reasons:
        print(f"- {r}")
    if v.unresolved:
        print("Unresolved (fix, or review and accept with --accept <fingerprint>):")
        for fp in v.unresolved:
            print(f"  {fp}")
    if v.accepted:
        print("Accepted by a human reviewer (not verified by REFEREE): " + ", ".join(v.accepted))
    return EXIT_AUDIT_FAILED if v.verdict == Verdict.INVALID else EXIT_OK


def _status_line(name: str, st) -> str:
    first = st.detail.splitlines()[0] if st.detail else ""
    return f"{name}: {'ok' if st.ok else 'FAILED (' + st.kind + ')'}  {first}"


def cmd_adapter(args: argparse.Namespace) -> int:
    if bool(args.environment) != bool(args.experiment):
        raise UsageError("--environment and --experiment must be given together")
    a = FlagsmithAdapter()
    cli = a.check_cli()
    print(_status_line("cli", cli))
    if not cli.ok:
        print("auth: skipped (CLI unavailable)")
        return EXIT_AUDIT_FAILED
    if a.real:  # authenticated requests through the real CLI are disabled while the destination is unverified
        from .live import DESTINATION_UNVERIFIED
        print(f"auth: skipped (LIVE MODE DISABLED: {DESTINATION_UNVERIFIED})")
        return EXIT_USAGE
    auth = a.validate_auth()
    print(_status_line("auth", auth))
    if not auth.ok:
        return EXIT_AUDIT_FAILED
    if args.environment and args.experiment:
        try:
            res = a.get_results(args.environment, args.experiment)
        except ValueError as e:
            raise UsageError(str(e)) from e
        except RuntimeError as e:  # message is already sanitized by the adapter
            print(f"results: FAILED  {e}", file=sys.stderr)
            return EXIT_AUDIT_FAILED
        print(json.dumps(res.model_dump(mode="json"), indent=2))
    return EXIT_OK


_PROV_LABEL = {"live": "live Flagsmith configuration", "snapshot": "Flagsmith configuration (snapshot)",
               "static-vs-live": "repository evidence compared with Flagsmith configuration",
               "static": "static repository evidence", "heuristic": "heuristic inference",
               "unknown": "unknown / unavailable evidence"}


def _env_default(name: str) -> str | None:
    import os
    return os.environ.get(name) or None


def _live_client(repo_root: Path):
    """The client cmd_experiment uses. In production this is the real CLI, which is refused; tests replace this
    factory with a client over recorded responses."""
    from .live import ReadOnlyClient
    return ReadOnlyClient(repo_root=repo_root)


def _report_target(args: argparse.Namespace, repo: Path) -> Path | None:
    if not args.report:
        return None
    from .snapshot import is_inside
    target = Path(args.report)
    if target.suffix.lower() != ".md":
        raise UsageError("--report must name a .md file")
    if is_inside(target, repo):
        raise UsageError("--report must be outside the audited repository (it would be scanned, and could be committed)")
    if os.path.lexists(target):
        raise UsageError(f"--report target already exists (REFEREE never overwrites a report): {target.name}")
    if not target.parent.is_dir():
        raise UsageError(f"--report directory does not exist: {target.parent}")
    return target


def _snapshot_config(args: argparse.Namespace, repo: Path):
    """Read a Flagsmith configuration snapshot (files captured with the Flagsmith CLI). No network, no process."""
    from .live import LiveError, retrieve
    from .snapshot import SnapshotClient, is_inside, missing_capture_commands, read_manifest
    if args.environment:
        raise UsageError("--environment is not used with --snapshot (the key stays in your shell when you capture)")
    try:
        client = SnapshotClient(Path(args.snapshot))
        manifest = read_manifest(client.directory)
    except LiveError as e:
        print(f"FLAGSMITH SNAPSHOT UNUSABLE ({e.kind}): {e.detail}", file=sys.stderr)
        return None, EXIT_AUDIT_FAILED
    if is_inside(client.directory, repo):
        raise UsageError("keep the Flagsmith snapshot outside the audited repository: it is configuration data that "
                         "must not be scanned, patched or committed")
    ids = {}
    for name, given, key in (("--project", args.project, "project"), ("--experiment-id", args.experiment_id, "experiment")):
        if given is not None and not str(given).isdigit():
            raise UsageError(f"{name} must be a positive integer")
        recorded = manifest.get(key)
        if given is not None and recorded is not None and int(given) != recorded:
            raise UsageError(f"{name} {given} does not match the snapshot ({key} {recorded})")
        value = int(given) if given is not None else recorded
        if not value or value <= 0:
            raise UsageError(f"{name} is required (or record \"{key}\" in snapshot.json)")
        ids[key] = value
    try:
        cfg = retrieve(client, ids["project"], ids["experiment"], SnapshotClient.ENV_TOKEN)
    except LiveError as e:
        print(f"FLAGSMITH EVIDENCE UNAVAILABLE ({e.kind}): {e.detail}", file=sys.stderr)
        if e.kind == "not_found":
            required, optional = missing_capture_commands(client.directory, ids["project"], ids["experiment"])
            if required or optional:
                print("Capture it with the Flagsmith CLI (read-only GET requests you run yourself; set "
                      "FLAGSMITH_ENVIRONMENT in your shell, REFEREE never needs the key):", file=sys.stderr)
            for c in required:
                print(f"  {c}", file=sys.stderr)
            for c in optional:
                print(f"  {c}   (optional: warehouse status)", file=sys.stderr)
        print("No verdict produced: an audit without the experiment's Flagsmith configuration cannot pass.",
              file=sys.stderr)
        return None, EXIT_AUDIT_FAILED
    cfg.source = "snapshot"
    cfg.environment_name = manifest.get("environment_name") or "(not recorded in the snapshot)"
    cfg.snapshot_info = {"directory": client.directory.name, "captured_at": manifest.get("captured_at"),
                         "synthetic": bool(manifest.get("synthetic", False)), "note": manifest.get("note")}
    return cfg, EXIT_OK


def cmd_experiment(args: argparse.Namespace) -> int:
    from .live import DESTINATION_UNVERIFIED, LiveError, audit, retrieve
    repo = Path(args.path)
    if not repo.is_dir():
        raise UsageError(f"not a directory: {args.path}")
    if args.experiment_id is not None and args.experiment_id <= 0:
        raise UsageError("--experiment-id must be a positive integer")
    if args.json and args.apply:
        raise UsageError("--json and --apply cannot be combined (approval is interactive)")
    report_path = _report_target(args, repo)
    if args.snapshot:
        cfg, rc = _snapshot_config(args, repo)
        if cfg is None:
            return rc
    else:
        if args.experiment_id is None:
            raise UsageError("--experiment-id is required (or use --snapshot DIR)")
        project = args.project or _env_default("FLAGSMITH_PROJECT")
        if not project or not str(project).isdigit():
            raise UsageError("--project <numeric project id> is required (or set FLAGSMITH_PROJECT)")
        env_key = args.environment or _env_default("FLAGSMITH_ENVIRONMENT")
        client = _live_client(repo)
        if client.real_cli:  # live authenticated requests are disabled: nothing is sent, no process is started
            print(f"LIVE MODE DISABLED: {DESTINATION_UNVERIFIED}", file=sys.stderr)
            print("Offline alternative: capture the configuration with the Flagsmith CLI yourself and run "
                  "`referee experiment <repo> --snapshot <dir>` (see docs/flagsmith-snapshot.md).", file=sys.stderr)
            return EXIT_USAGE
        try:
            cfg = retrieve(client, int(project), args.experiment_id, env_key)
        except LiveError as e:  # detail is already redacted
            print(f"LIVE EVIDENCE UNAVAILABLE ({e.kind}): {e.detail}", file=sys.stderr)
            for r in client.log:
                print(f"  {r}", file=sys.stderr)
            print("No verdict produced: an audit without verified live configuration cannot pass.", file=sys.stderr)
            return EXIT_AUDIT_FAILED
    try:
        report, combined = audit(cfg, repo, args.exclude or [], tuple(args.accept or []))
    except ValueError as e:  # invalid --exclude
        raise UsageError(str(e)) from e
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        _print_live(report)
    patches = build_patches(combined)
    if patches and not args.json:
        if args.apply:  # each diff is shown once, in the approval prompt
            print(f"\nPROPOSED CORRECTIONS: {len(patches)} patch(es), shown one by one for approval below.")
        else:
            print("\nPROPOSED CORRECTIONS (not applied)")
            print(render_preview(patches))
            print("Dry run: nothing was changed. Re-run with --apply to review and approve each patch.")
    approval, approved, applied, after = ("not requested (dry run)" if patches else "n/a"), [], [], None
    rc = EXIT_OK
    if args.apply and patches:
        rc, approved, applied = _review_and_apply(args, patches)
        approval = "rejected" if rc == EXIT_OK else "not applied (refused or failed)"
        if rc == EXIT_OK and applied:  # rescan: the same Flagsmith configuration against the patched files
            after, _ = audit(cfg, repo, args.exclude or [], tuple(args.accept or []))
            _print_rescan([it.finding for it in report.items], [it.finding for it in after.items],
                          report.verdict, after.verdict)
    if report_path is not None:
        from .report import render, write
        try:
            write(report_path, render(report, repository_label=args.path, patches=patches, approval=approval,
                                      approved=approved, applied=applied, after=after))
            # with --json, stdout must stay one valid JSON document
            print(f"\nReport written: {report_path}", file=sys.stderr if args.json else sys.stdout)
        except OSError as e:
            print(f"Error: could not write the report ({e.strerror or type(e).__name__})", file=sys.stderr)
            return EXIT_USAGE
    if rc != EXIT_OK:
        return rc
    final = after if after is not None else report  # after an approved change, the exit code describes the code now
    return EXIT_AUDIT_FAILED if final.verdict.verdict == Verdict.INVALID else EXIT_OK


def _age(captured_at) -> str:
    """' (N days ago)' for an ISO-8601 capture time; '' if it is missing or unparseable (never guessed)."""
    from datetime import datetime, timezone
    if not isinstance(captured_at, str):
        return ""
    try:
        t = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    except ValueError:
        return " (capture time not in ISO-8601 format)"
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    days = (datetime.now(timezone.utc) - t).days
    if days < 0:
        return " (capture time is in the future: check the snapshot)"
    return f" ({days} day(s) ago; capture again if the experiment has changed)"


def _print_live(r) -> None:
    e = r.experiment
    snap = r.flagsmith_source == "snapshot"
    if snap:
        s = r.snapshot or {}
        print("REFEREE - EXPERIMENT AUDIT (Flagsmith configuration from a snapshot)\n")
        print(f"Flagsmith data: snapshot '{s.get('directory')}', captured {s.get('captured_at') or 'at an unrecorded time'}"
              f"{_age(s.get('captured_at'))} with the Flagsmith CLI. Read from files: REFEREE sent no network request "
              "and did not re-check it live.")
        if s.get("synthetic"):
            print("               ** SYNTHETIC DEMO DATA (snapshot.json says so): not a real Flagsmith project **")
        print()
    else:
        print("REFEREE - LIVE EXPERIMENT AUDIT\n")
    print(f"Experiment   : {e['name']} (id {e['id']})")
    print(f"{'Status      ' if snap else 'Live status '} : {e['status']}  "
          f"(started {e['started_at'] or '-'}, ended {e['ended_at'] or '-'})")
    print(f"Environment  : {e['environment']}   Project: {e['project_id']}")
    feat = e["feature"]
    print(f"Feature      : {feat['name']} (id {feat['id']}, {feat['type']}, control value {feat['control_value']!r})")
    for v in feat["variations"]:
        print(f"  variation  : key {v['key']!r}  value {v['value']!r}  id {v['id']}")
    for m in e["metrics"]:
        print(f"Metric       : {m['name']} (id {m['id']}) event {m['event']!r} [{m['aggregation']}, {m['direction']}]")
    print(f"Warehouse    : {e['warehouse']}")
    print(f"Repository   : {r.repository}" + ("   ** SYNTHETIC FIXTURE (not production code) **" if r.synthetic_repository else ""))
    for title, provs in ((f"FLAGSMITH CONFIGURATION ({'snapshot' if snap else 'live'})", {"live"}),
                         ("REPOSITORY COMPARISON", None)):
        print(f"\n{title}")
        for it in r.items:
            x = it.finding
            is_live = x.rule_id.startswith("LF1")
            if (provs is not None) != is_live:
                continue
            loc = f"  {x.file}:{x.line}" if x.file and x.line else (f"  {x.file}" if x.file else "")
            prov = "code-vs-flagsmith" if snap and it.provenance == "static-vs-live" else it.provenance
            print(f"[{ICON[x.status]}] {x.rule_id} {x.title}{loc}  <{prov}>")
            if x.status != Status.PASS or is_live:
                if x.evidence:
                    print(f"           evidence: {x.evidence}")
                print(f"           why: {x.explanation}")
                if x.status != Status.PASS:
                    print(f"           fix: {x.remediation}")
    v = r.verdict
    print(f"\nFINAL VERDICT: {v.verdict.value}   (evidence basis: {v.evidence_basis})")
    n_unknown = sum(1 for it in r.items if it.finding.status == Status.UNKNOWN)
    if n_unknown:
        print(f"NOT A CLEAN AUDIT: {n_unknown} check(s) are UNKNOWN (evidence missing or not analysable); "
              "they are never counted as passed.")
    if v.referee_diagnosis:
        print("Diagnosis: " + "; ".join(v.referee_diagnosis))
    for reason in v.reasons:
        print(f"- {reason}")
    if v.unresolved:
        print("Unresolved (fix, or review and accept with --accept <fingerprint>): " + ", ".join(v.unresolved))
    if v.accepted:
        print("Accepted by a human reviewer (not verified by REFEREE): " + ", ".join(v.accepted))
    counts: dict[str, int] = {}
    for it in r.items:
        counts[it.provenance] = counts.get(it.provenance, 0) + 1
    print("\nEVIDENCE")
    for k, label in _PROV_LABEL.items():
        if k == ("live" if snap else "snapshot"):
            continue
        print(f"- {label}: {counts.get(k, 0)} finding(s)")
    print("Flagsmith evidence read (files):" if snap else "Read-only requests (GET only):")
    for q in r.requests:
        print(f"  {q}")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="referee", description="Audit Flagsmith experiment instrumentation.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("path", nargs="?", default=".")
        sp.add_argument("--metric-event", action="append", help="event name from your Flagsmith metric (repeatable)")
        sp.add_argument("--exclude", action="append", metavar="PATH",
                        help="path relative to the scan root to skip, with everything below it (repeatable)")

    s = sub.add_parser("scan"); common(s); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_scan)
    s = sub.add_parser("fix"); common(s); s.add_argument("--apply", action="store_true"); s.set_defaults(fn=cmd_fix)
    s = sub.add_parser("undo"); s.add_argument("path", nargs="?", default="."); s.add_argument("--force", action="store_true"); s.set_defaults(fn=cmd_undo)
    s = sub.add_parser("verdict"); common(s)
    s.add_argument("--flagsmith-decision", choices=[d.value for d in FlagsmithDecision],
                   help="Flagsmith's decision, copied from the dashboard (until the results schema is verified)")
    s.add_argument("--accept", action="append", help="fingerprint of a reviewed WARNING/UNKNOWN (never accepts a FAIL)")
    s.set_defaults(fn=cmd_verdict)
    s = sub.add_parser("adapter-check"); s.add_argument("--environment"); s.add_argument("--experiment"); s.set_defaults(fn=cmd_adapter)
    s = sub.add_parser("experiment", help="audit the repository against a Flagsmith experiment's configuration, read "
                                          "from a snapshot captured with the Flagsmith CLI (--snapshot); direct live "
                                          "access is DISABLED (API destination isolation is unverified)")
    s.add_argument("path", nargs="?", default=".")
    s.add_argument("--snapshot", metavar="DIR", help="directory of Flagsmith CLI output (experiment.json, feature.json, "
                                                     "metric-<id>.json); REFEREE makes no network request")
    s.add_argument("--report", metavar="FILE.md", help="also write a Markdown audit report (never overwrites)")
    s.add_argument("--experiment-id", type=int, help="required without --snapshot; with it, defaults to snapshot.json")
    s.add_argument("--project", help="Flagsmith project id (default: $FLAGSMITH_PROJECT)")
    s.add_argument("--environment", help="environment key; if omitted, the project's environments are searched "
                                         "(default: $FLAGSMITH_ENVIRONMENT). Never printed.")
    s.add_argument("--exclude", action="append", metavar="PATH")
    s.add_argument("--accept", action="append", help="fingerprint of a reviewed WARNING/UNKNOWN (never accepts a FAIL)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--apply", action="store_true", help="review and approve proposed local patches one by one")
    s.set_defaults(fn=cmd_experiment)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except UsageError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
