# REFEREE Phase 1.1: Technical Review Report

> **Archived engineering record (Phase 1.1).** Moved from the repository root (`TECHNICAL_REVIEW_PHASE_1_1.md`) during the Phase 1.7 publication preparation. Edits for publication only: local paths normalised (`<repo>` = the project checkout, `<demo-repo>` = a separate local demo repository that is not part of this project), the synthetic live-audit fixture renamed `fixtures/live_experiment` (its old name contained a development experiment ID), and references to other reports pointed at their new locations. Findings, results and numbers are unchanged. For the current status see the [README](../../README.md) and the [documentation index](../README.md).

Result: **114 tests pass** (56 original + 58 new). CLI run against all four fixtures. Phase 2 not started.

## Issues raised in review, and what was found

| # | Reviewer issue | Verified against code? | Resolution |
|---|----------------|------------------------|-----------|
| A | SHIP possible despite medium WARNINGs | **Yes, real.** Only high-severity FAIL and non-info UNKNOWN blocked. | Any FAIL -> INVALID. Medium/high WARNING and non-info UNKNOWN block the positive verdict unless explicitly accepted (`--accept`); FAILs can never be accepted. `SHIP` renamed `SHIP-ELIGIBLE`. |
| B | RF006 auto-fix could produce a syntax error | **Yes, real.** Inserted `await` at any `process.exit()`. | Auto-fix only when provably safe (async function, or ES-module top level, standalone statement). Otherwise recommendation-only with the reason. Patched output verified with `node --check`. |
| C | RF004 cross-file identity gives wrong PASS | **Partly.** Other-file identify already gave UNKNOWN, never PASS. Real gaps: any `identity:` key counted as identify; same-file PASS overstated. | `identity:` counts only inside `init(...)`; same-file PASS labelled `[heuristic]`; regression tests prove other-file identity never passes. |
| D | RF001 trusts package.json range | **Yes, real.** | Reads node_modules, package-lock (v1-v3), yarn (classic/berry), pnpm. Range alone is never PASS (low WARNING; medium if it permits old versions). |
| E | Approval robustness | **Partly.** Traversal was blocked by resolve(); no rollback, non-atomic writes, symlinked `.referee` unchecked. | Pre-validation, symlink rejection, atomic writes, rollback on failure, interrupted-write test. |

## Additional bug found by the new tests
CRLF files: patch generation normalised line endings, so applying to Windows-style files always failed the "changed since scan" check. Fixed; apply and undo now preserve exact bytes.

## Existing tests changed (intentional behaviour changes)
4 of the original 56 were updated, because the behaviour they asserted was the flaw being fixed: declared range -> PASS (now WARNING), `^12.3.0` -> FAIL (now medium WARNING; exact pin still FAIL), top-level CommonJS flush "fixable" (now recommendation-only), `SHIP` (renamed). The other 52 pass unchanged. The valid fixture gained a lockfile so it stays fully clean.

## Remaining known limitations
See README ("Known limitations"). Main ones: heuristic text analysis rather than an AST, JS/TS + shell only, best-effort lockfile regexes, no Python call-pattern scanning.

## Not done (out of scope by instruction)
Results schema, runtime diagnosis, rollout, dashboard. Blocked on a real results JSON (`flagsmith api "api/v1/environments/<env>/experiments/<id>/results/"`).
