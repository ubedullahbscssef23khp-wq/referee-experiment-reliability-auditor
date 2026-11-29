# Phase 1.6 — Checkpoint (COMPLETE: PARTIALLY QUALIFIED)

> **Archived engineering record (Phase 1.6).** Moved from the repository root (`PHASE_1_6_CHECKPOINT.md`) during the Phase 1.7 publication preparation. Edits for publication only: local paths normalised (`<repo>` = the project checkout, `<demo-repo>` = a separate local demo repository that is not part of this project), the synthetic live-audit fixture renamed `fixtures/live_experiment` (its old name contained a development experiment ID), and references to other reports pointed at their new locations. Findings, results and numbers are unchanged. For the current status see the [README](../../README.md) and the [documentation index](../README.md).

Updated: 2026-11-28. Full record: [`phase-1.6-security-review.md`](../security/phase-1.6-security-review.md); commands and numbers: [`phase-1.6-test-evidence.md`](../security/phase-1.6-test-evidence.md).

## How to work in this repository
- Interpreter: `C:\Python314\python.exe` (3.14.3, pytest 9.0.2, pydantic 2.12.5). The test command is `C:\Python314\python.exe -m pytest -q -p no:cacheprovider`.
- Never use `.venv`, and never use bare `python`, `pytest` or `referee`: PATH resolves into `.venv` in this shell.
- Protected, never accessed: `.venv`, `flagsmith.json`, `_restore`, `<demo-repo>`. No live Flagsmith, credentials or external network.
- Live mode is disabled by design; do not enable it.

## Batches
| Batch | Status |
|---|---|
| A API destination | DONE at application level (P16-A1 fixed; trust policy; loopback integration; suite-wide network guard). Real CLI destination isolation: **BLOCKED**, needs authorization and a network-isolated sandbox. |
| B Replace race | DONE on Windows (P15-02 residual closed via write-denied handle + POSIX-semantics rename). POSIX: residual remains. |
| C Paths/links | DONE: 31 passed, 2 skipped (real symlinks, WinError 1314). |
| D Portability | PARTIAL: static checks only; no POSIX or Python 3.10–3.13 runs. |
| E Floods | DONE: 200 per group plus a same-status summary; 960 KB peak 127.1 → 26.9 MB. |
| F JSX | DONE (conservative): P16-F1 fixed; no JSX parser. |

## Files
- **Modified:** `src/referee/approval.py`, `src/referee/live.py`, `src/referee/scanner.py`, `tests/conftest.py`, `tests/test_apply_integrity.py`, `tests/test_backup_boundary.py`, `tests/test_hardening.py`, `tests/test_scanner_robustness.py`, `README.md`.
- **Created:** `tests/test_api_destination.py`, `tests/test_loopback_integration.py`, `tests/test_path_qualification.py`, `tests/test_jsx_conservative.py`, [`phase-1.6-checkpoint.md`](phase-1.6-checkpoint.md), [`phase-1.6-security-review.md`](../security/phase-1.6-security-review.md), [`phase-1.6-test-evidence.md`](../security/phase-1.6-test-evidence.md).

## Latest results
- Full suite: 792 collected, 780 passed, 0 failed, 0 errors, 12 skipped, exit 0, 94.7 s.
- Decoy-CLI run: identical, and the decoy was never invoked.

## Remaining work and next exact action
1. **Destination isolation (needs explicit authorization):** run the real `flagsmith` CLI in a network-isolated sandbox with synthetic credentials and a loopback endpoint, to determine URL precedence, redirect and credential-forwarding behaviour.
2. **CI:** run the suite in CI on Linux and on Python 3.12/3.13 (command in the evidence file).
