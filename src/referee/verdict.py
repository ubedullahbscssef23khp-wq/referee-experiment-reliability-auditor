"""Verdict logic. REFEREE never recomputes Bayesian stats, SRM, or winners.

Three outcomes:
  INVALID        any FAIL: the data cannot be trusted until it is fixed.
  KEEP RUNNING   no Flagsmith result, a non-winning result, or unresolved items.
  SHIP-ELIGIBLE  Flagsmith says "winning" AND there are no FAILs AND every finding that is not a PASS
                 (any WARNING or UNKNOWN, whatever its severity) has been explicitly accepted by a human.
                 This is eligibility, not a decision: ending the experiment and rolling out are manual.

Evidence policy (Phase 1.2): absence of evidence is never evidence of correctness. An unverified SDK
version (low WARNING) or variation keys that cannot be checked from the repository (info UNKNOWN) block
SHIP-ELIGIBLE exactly like any other unresolved item. A human may accept them, and the report then says
so (`evidence_basis = "human-accepted"`) instead of presenting them as verified. A FAIL is never acceptable.
"""
from __future__ import annotations

from typing import Iterable, Optional

from .models import (FlagsmithDecision, ScanReport, Severity, Status, Verdict, VerdictReport, normalize_fingerprint)

# Kept for import compatibility only. Since Phase 1.2 every WARNING/UNKNOWN blocks SHIP-ELIGIBLE regardless of severity.
BLOCKING_WARNING = {Severity.MEDIUM, Severity.HIGH}


def build_verdict(report: ScanReport, decision: Optional[FlagsmithDecision] = None,
                  decision_source: str = "none", accepted: Iterable[str] = ()) -> VerdictReport:
    accepted_set = {normalize_fingerprint(a) for a in accepted}
    fails = [x for x in report.findings if x.status == Status.FAIL]
    reviewable = [x for x in report.findings if x.status in (Status.WARNING, Status.UNKNOWN)]
    unresolved = [x for x in reviewable if x.fingerprint not in accepted_set]  # FAILs can never be accepted
    used_accepts = sorted({x.fingerprint for x in reviewable if x.fingerprint in accepted_set})
    flag_text = decision.value if decision else None
    base = dict(flagsmith_result=flag_text, flagsmith_result_source=decision_source if decision else "none",
                accepted=used_accepts)
    unresolved_fp = [x.fingerprint for x in unresolved]

    if fails:
        return VerdictReport(verdict=Verdict.INVALID,
                             referee_diagnosis=[f"{x.rule_id} {x.title} ({x.fingerprint})" for x in fails],
                             reasons=["Instrumentation defects can invalidate the data; fix them before trusting any result."],
                             unresolved=unresolved_fp, evidence_basis="defective", **base)
    # --exclude is a reviewer decision to leave code unaudited: like --accept, it can never be "verified".
    human = bool(used_accepts or report.excluded)
    basis = "incomplete" if unresolved else ("human-accepted" if human else "verified")
    if decision is None:
        return VerdictReport(verdict=Verdict.KEEP_RUNNING, referee_diagnosis=[],
                             reasons=["No verified Flagsmith result available; nothing to ship yet."],
                             unresolved=unresolved_fp, evidence_basis=basis, **base)
    if decision != FlagsmithDecision.WINNING:
        return VerdictReport(verdict=Verdict.KEEP_RUNNING, referee_diagnosis=[],
                             reasons=[f"Flagsmith reports {decision.value}."], unresolved=unresolved_fp,
                             evidence_basis=basis, **base)
    if unresolved:
        return VerdictReport(verdict=Verdict.KEEP_RUNNING, referee_diagnosis=unresolved_fp,
                             reasons=["Flagsmith reports winning, but unverified or unresolved findings block SHIP-ELIGIBLE.",
                                      "Fix them, or review and accept each with --accept <fingerprint>."],
                             unresolved=unresolved_fp, evidence_basis=basis, **base)
    reasons = ["Flagsmith reports a winning variation; no FAILs."]
    if used_accepts:
        reasons.append(f"{len(used_accepts)} unverified finding(s) were accepted by a human reviewer, not verified "
                       "by REFEREE: " + ", ".join(used_accepts))
    if report.excluded:
        reasons.append("Paths excluded by the reviewer were not audited: " + ", ".join(report.excluded))
    if not human:
        reasons.append("Every check passed on repository evidence.")
    reasons.append("Eligibility only: ending the experiment and rolling out remain manual, human decisions.")
    return VerdictReport(verdict=Verdict.SHIP_ELIGIBLE, referee_diagnosis=[], reasons=reasons,
                         unresolved=[], evidence_basis=basis, **base)
