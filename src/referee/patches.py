"""Turn fixable findings into reviewable patches. Nothing here writes to disk."""
from __future__ import annotations

import difflib
import hashlib
import re
from collections import defaultdict
from pathlib import Path

from .models import Finding, Patch, ScanReport


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _edit_line(line: str, finding: Finding) -> str:
    """Edit one line while preserving its line ending (CRLF files stay CRLF)."""
    cr = "\r" if line.endswith("\r") else ""
    return _edit_text(line[:-1] if cr else line, finding) + cr


def _edit_text(line: str, finding: Finding) -> str:
    fix = finding.meta.get("fix")
    if fix == "add_key":
        key = finding.meta["key"]
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            return stripped[:-1].rstrip() + f" --key {key} \\"
        return stripped + f" --key {key}"
    if fix == "replace_literal":
        old, new = finding.meta["old"], finding.meta["new"]
        return re.sub(rf"(['\"`]){re.escape(old)}\1", lambda m: f"{m.group(1)}{new}{m.group(1)}", line, count=1)
    raise ValueError(f"unsupported fix {fix}")


def build_patches(report: ScanReport) -> list[Patch]:
    root = Path(report.root)
    by_file: dict[str, list[Finding]] = defaultdict(list)
    for fd in report.findings:
        if fd.fixable and fd.file and fd.line and fd.meta.get("fix"):
            by_file[fd.file].append(fd)
    patches: list[Patch] = []
    for rel, items in sorted(by_file.items()):
        with open(root / rel, encoding="utf-8", newline="") as fh:  # newline="" keeps \r\n intact
            original = fh.read()
        if "\r" in original.replace("\r\n", ""):
            # Phase 1.5 (P15-05): a lone CR is a line break to the scanner but not to this LF-based editor, so line
            # numbers would point at different lines (it raised IndexError or edited the wrong line). No automatic
            # patch for such a file; its findings are still reported.
            continue
        lines = original.split("\n")
        for fd in sorted(items, key=lambda x: x.line or 0, reverse=True):  # bottom-up keeps line numbers valid
            idx = (fd.line or 1) - 1
            if fd.meta["fix"] == "insert_before":
                indent = re.match(r"[ \t]*", lines[idx]).group(0)
                cr = "\r" if lines[idx].endswith("\r") else ""
                lines.insert(idx, indent + fd.meta["text"] + cr)
            else:
                lines[idx] = _edit_line(lines[idx], fd)
        new = "\n".join(lines)
        if new == original:
            continue
        diff = "".join(difflib.unified_diff(original.splitlines(True), new.splitlines(True),
                                            fromfile=f"a/{rel}", tofile=f"b/{rel}"))
        pid = sha256(rel + new)[:10]
        patches.append(Patch(patch_id=pid, file=rel, rule_ids=sorted({x.rule_id for x in items}),
                             description="; ".join(sorted({x.title for x in items})),
                             original_sha256=sha256(original), new_content=new, diff=diff))
    return patches
