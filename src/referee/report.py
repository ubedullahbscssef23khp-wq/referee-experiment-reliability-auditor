"""Markdown audit report (`referee experiment ... --report FILE.md`).

The report repeats only what the audit established: the Flagsmith configuration it read (and where from), the
findings with their evidence, the verdict, what was proposed, what a human approved, and the rescan result.
It never contains the environment key, and it is written with exclusive creation (an existing file is never
overwritten)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import __version__
from .models import Finding, Patch, Status

_ORDER = {Status.FAIL: 0, Status.UNKNOWN: 1, Status.WARNING: 2, Status.PASS: 3}


def _cell(s: Any) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ").replace("\r", " ").replace("`", "'")


def _warehouse(w: Any) -> str:
    if isinstance(w, list):
        return ", ".join(f"{_cell(x.get('type'))} id {x.get('id')}: `{_cell(x.get('status'))}`" for x in w) or "none"
    return _cell(w)


def _loc(x: Finding) -> str:
    return f"{x.file}:{x.line}" if x.file and x.line else (x.file or "-")


def rescan_delta(before: list[Finding], after: list[Finding]) -> dict[str, list[Finding]]:
    """Compare non-PASS findings by (rule, file, title); line numbers are ignored because a patch may move them."""
    def open_items(xs: list[Finding]) -> dict[tuple, Finding]:
        return {(x.rule_id, x.file, x.title): x for x in xs if x.status != Status.PASS}
    b, a = open_items(before), open_items(after)
    return {"resolved": [b[k] for k in b if k not in a], "remaining": [a[k] for k in a if k in b],
            "new": [a[k] for k in a if k not in b]}


def render(report: Any, *, repository_label: str, patches: list[Patch], approval: str,
           approved: list[str], applied: list[str], after: Optional[Any]) -> str:
    e, v = report.experiment, report.verdict
    snap = report.snapshot or {}
    if report.flagsmith_source == "snapshot":
        source = (f"snapshot `{_cell(snap.get('directory', '?'))}`, captured {_cell(snap.get('captured_at') or 'at an unrecorded time')}"
                  " with the Flagsmith CLI; read from files, REFEREE sent no network request")
        if snap.get("synthetic"):
            source += ". **Synthetic demo data, not a real Flagsmith project.**"
    else:
        source = "live Flagsmith API (read-only GET requests)"
    feat = e["feature"]
    lines = [
        "# REFEREE audit report", "",
        f"Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} by REFEREE {__version__}.", "",
        "| | |", "|---|---|",
        f"| Repository | `{_cell(repository_label)}`{' (synthetic fixture)' if report.synthetic_repository else ''} |",
        f"| Flagsmith data | {source} |",
        f"| Experiment | {_cell(e['name'])} (id {e['id']}), status `{_cell(e['status'])}` |",
        f"| Feature | `{_cell(feat['name'])}` (id {feat['id']}), control value `{_cell(feat['control_value'])}` |",
        "| Variations | " + (", ".join(f"key `{_cell(x['key'])}` value `{_cell(x['value'])}`" for x in feat["variations"]) or "none") + " |",
        "| Metrics | " + (", ".join(f"{_cell(m['name'])}: event `{_cell(m['event'])}`" for m in e["metrics"]) or "none") + " |",
        f"| Warehouse | {_warehouse(e['warehouse'])} |", "",
        f"## Verdict: {(after.verdict if after is not None else v).verdict.value}", ""]
    if after is not None:
        lines += [f"- Before the approved change: **{v.verdict.value}** (evidence basis: {v.evidence_basis}).",
                  f"- After the approved change and a rescan: **{after.verdict.verdict.value}** "
                  f"(evidence basis: {after.verdict.evidence_basis}).", ""]
    else:
        lines += [f"Evidence basis: **{v.evidence_basis}**.", ""]
    lines += [f"- {_cell(r)}" for r in v.reasons]
    if v.unresolved:
        lines += ["", "Unresolved (fix, or review and accept with `--accept <fingerprint>`): "
                  + ", ".join(f"`{_cell(u)}`" for u in v.unresolved)]
    lines += ["", "## Findings", "", "| Status | Rule | Finding | Location | Evidence source |", "|---|---|---|---|---|"]
    items = sorted(report.items, key=lambda it: _ORDER[it.finding.status])
    for it in items:
        x = it.finding
        lines.append(f"| {x.status.value} | {x.rule_id} | {_cell(x.title)} | `{_cell(_loc(x))}` | {it.provenance} |")
    details = [it.finding for it in items if it.finding.status != Status.PASS]
    if details:
        lines += ["", "### Details"]
        for x in details:
            lines += ["", f"**{x.status.value} {x.rule_id}: {_cell(x.title)}** (`{_cell(_loc(x))}`)", ""]
            if x.evidence:
                lines += [f"    {x.evidence}", ""]
            lines += [f"- Why: {_cell(x.explanation)}", f"- Recommended action: {_cell(x.remediation)}"]
    lines += ["", "## Proposed changes and approval", ""]
    if not patches:
        lines.append("No automatic fix is available for these findings.")
    for p in patches:
        state = "applied" if p.file in applied else ("approved" if p.patch_id in approved else approval)
        lines.append(f"- Patch `{p.patch_id}` for `{_cell(p.file)}` ({', '.join(p.rule_ids)}): {_cell(p.description)}. "
                     f"Status: **{state}**.")
    if after is not None:
        d = rescan_delta([it.finding for it in report.items], [it.finding for it in after.items])
        lines += ["", "## Rescan after the approved change", "",
                  f"Verdict before: **{v.verdict.value}**. Verdict after: **{after.verdict.verdict.value}** "
                  f"(evidence basis: {after.verdict.evidence_basis}). The patched files were re-read; the Flagsmith "
                  "configuration was not re-read.", ""]
        for label in ("resolved", "remaining", "new"):
            for x in d[label]:
                lines.append(f"- {label}: {x.status.value} {x.rule_id} {_cell(x.title)} (`{_cell(_loc(x))}`)")
        if applied:
            lines += ["", f"Undo with `referee undo {_cell(repository_label)}`."]
    lines += ["", "## Evidence read", ""] + [f"- `{_cell(r)}`" for r in report.requests]
    lines += ["", "---", "REFEREE does not compute experiment statistics or choose a winner; Flagsmith remains the source "
              "of truth for results. A verdict is an engineering assessment of the instrumentation only."]
    return "\n".join(lines) + "\n"


def write(path: Path, text: str) -> None:
    with open(path, "x", encoding="utf-8", newline="\n") as fh:   # never overwrite an existing file
        fh.write(text)
