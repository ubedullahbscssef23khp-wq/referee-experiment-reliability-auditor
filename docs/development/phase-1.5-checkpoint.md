# Phase 1.5 — Checkpoint (COMPLETE)

> **Archived engineering record (Phase 1.5).** Moved from the repository root (`PHASE_1_5_CHECKPOINT.md`) during the Phase 1.7 publication preparation. Edits for publication only: local paths normalised (`<repo>` = the project checkout, `<demo-repo>` = a separate local demo repository that is not part of this project), the synthetic live-audit fixture renamed `fixtures/live_experiment` (its old name contained a development experiment ID), and references to other reports pointed at their new locations. Findings, results and numbers are unchanged. For the current status see the [README](../../README.md) and the [documentation index](../README.md).

Updated: 2026-11-28. Phase 1.5 is complete; the full record is [`phase-1.5-security-review.md`](../security/phase-1.5-security-review.md).
Interpreter for all work: `C:\Python314\python.exe` (Python 3.14.3, pytest 9.0.2, pydantic 2.12.5). Never `.venv`,
never bare `python`/`referee` (PATH resolves into `.venv`). Protected and never accessed: `.venv`, `flagsmith.json`,
`_restore`, `<demo-repo>`.

- Completed batches: 0 (baseline), 1 (threat model), 2-3 (filesystem/lifecycle; P15-01..04, P15-06), 4 (scanner; P15-05),
  5-6 (static API/CLI/subprocess audit), 7 (test integrity; P15-T1, P15-T2), 8 (offline demo), 9 (remediation), 10 (final verification).
- Latest full suite: 691 collected, 681 passed, 0 failed, 0 errors, 10 skipped, 0 xfailed, exit 0, 71.7 s; decoy-CLI run identical.
- Known open items: API destination isolation UNVERIFIED (live disabled); P15-02 sub-millisecond residual; POSIX pinning absent; JSX coarse.
- Modified: `src/referee/approval.py`, `src/referee/scanner.py`, `src/referee/patches.py`, `tests/test_scanner_robustness.py`,
  `tests/test_live_experiment.py`, `README.md`. Created: `tests/test_apply_integrity.py`, this file, the final report.
- Next action: none pending in Phase 1.5.
