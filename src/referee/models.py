from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class Status(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    WARNING = "WARNING"
    UNKNOWN = "UNKNOWN"  # the scanner could not establish the answer


class Severity(str, Enum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


def posix_rel(path: Optional[str]) -> Optional[str]:
    """Repository-relative path with POSIX separators, so output is identical on every platform."""
    return path.replace("\\", "/") if path else path


def fingerprint(rule_id: str, file: Optional[str], line: Optional[int]) -> str:
    return f"{rule_id}@{posix_rel(file) or '-'}:{line if line else '-'}"


def normalize_fingerprint(fp: str) -> str:
    """Accept fingerprints copied from older Windows output (backslash separators)."""
    return fp.strip().replace("\\", "/")


class Finding(BaseModel):
    rule_id: str
    title: str
    status: Status
    severity: Severity
    file: Optional[str] = None
    line: Optional[int] = None
    evidence: Optional[str] = None
    explanation: str
    remediation: str
    fixable: bool = False
    # True when the result rests on textual/heuristic analysis rather than an established fact
    heuristic: bool = False
    # machine-readable fix instructions consumed by patches.py (never executed directly)
    meta: dict[str, str] = Field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.rule_id, self.file, self.line)


class ScanReport(BaseModel):
    root: str
    files_scanned: int
    metric_events: list[str] = Field(default_factory=list)
    findings: list[Finding]
    # paths the scanner deliberately did not read, with the reason (redirects, unreadable, outside root)
    skipped: list[str] = Field(default_factory=list)
    # --exclude paths the user supplied (root-relative, POSIX); a verdict built on them is not "verified"
    excluded: list[str] = Field(default_factory=list)

    def with_status(self, *statuses: Status) -> list[Finding]:
        return [f for f in self.findings if f.status in statuses]


class Patch(BaseModel):
    patch_id: str
    file: str
    rule_ids: list[str]
    description: str
    original_sha256: str
    new_content: str
    diff: str


class Verdict(str, Enum):
    SHIP_ELIGIBLE = "SHIP-ELIGIBLE"  # eligible only; the business decision stays with a human
    KEEP_RUNNING = "KEEP RUNNING"
    INVALID = "INVALID"


class FlagsmithDecision(str, Enum):
    """Vocabulary taken from Flagsmith's statistics glossary."""

    WINNING = "winning"
    LOSING = "losing"
    INCONCLUSIVE = "inconclusive"


class VerdictReport(BaseModel):
    verdict: Verdict
    referee_diagnosis: list[str]
    flagsmith_result: Optional[str] = None
    flagsmith_result_source: str = "none"
    reasons: list[str]
    unresolved: list[str] = Field(default_factory=list)  # fingerprints that block SHIP-ELIGIBLE
    accepted: list[str] = Field(default_factory=list)  # explicitly reviewed by a human
    # "verified": every check PASSed; "human-accepted": some unverified items were accepted by a reviewer;
    # "incomplete": unresolved items remain; "defective": at least one FAIL.
    evidence_basis: str = "incomplete"
