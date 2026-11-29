# REFEREE — Phase 1.5 Final Security Review

> **Archived engineering record (Phase 1.5).** Moved from the repository root (`PHASE_1_5_FINAL_SECURITY_REVIEW.md`) during the Phase 1.7 publication preparation. Edits for publication only: local paths normalised (`<repo>` = the project checkout, `<demo-repo>` = a separate local demo repository that is not part of this project), the synthetic live-audit fixture renamed `fixtures/live_experiment` (its old name contained a development experiment ID), and references to other reports pointed at their new locations. Findings, results and numbers are unchanged. For the current status see the [README](../../README.md) and the [documentation index](../README.md).

Date: 2026-11-28 · Repository: `<repo>` (not a Git repository; changes are tracked by a recorded size/timestamp inventory, not a diff) · Mode: offline only.

## A. Executive summary

**Release recommendation: READY FOR OFFLINE DEMO.** Not production-ready.

- Six product defects were found and fixed this phase, each reproduced before its fix and covered by a regression test:
  - four in the apply/undo integrity path;
  - one in scanner/patch line numbering, which produced wrong-line patches and a crash.
- The worst two were data-integrity defects:
  - **P15-02:** a user edit made during `fix --apply` was lost while success was reported;
  - **P15-05:** an auto-fix patch could edit the wrong line.
- No finding enabled writing outside the repository, bypassing human approval, or turning FAIL/UNKNOWN into positive evidence.
- **Unresolved:**
  - API destination isolation is still UNVERIFIED; live mode stays disabled with no override;
  - a sub-millisecond residual remains in P15-02;
  - directory pinning and the residuals it closes are Windows-only;
  - JSX lexing is coarse (conservative).
- The final complete suite with the permitted interpreter: **691 collected, 681 passed, 0 failed, 0 errors, 10 skipped, 0 xfailed, exit 0.**
- Two earlier full runs in this phase failed on wall-clock bounds under heavy machine load. They are recorded in §F with their root cause.

The session was interrupted by a usage limit. Work before the interruption is marked (pre) and work after resumption (post). All "pre" work was re-verified on disk and re-run after resumption.

## B. Scope and methodology

| Item | Value |
|---|---|
| Interpreter | `C:\Python314\python.exe` — Python 3.14.3, pytest 9.0.2, pydantic 2.12.5 (system; REFEREE not installed, imported via pytest `pythonpath = ["src"]` / `PYTHONPATH=src`) |
| Excluded, never accessed | `.venv`, `flagsmith.json`, `_restore`, `<demo-repo>`; every Flagsmith API/CLI call; network; package installation |
| Inventory | known root files by name only (no listing of the repository root), plus `src/`, `tests/`, `fixtures/` |
| Test-scope check | all test references to protected names create synthetic copies inside `tmp_path`; no test scans the repository root |
| Code inspected | `approval.py` (`_safe_target`, `_pinned_dirs`, `_write_new`, `_atomic_write`, `_restore`, `_replace_in`, `_verify_created`, `apply_patches`, `undo_last`), `scanner.py` (`Source`, lexer, `read_inside`, rules RF001–RF006, RF000 paths), `patches.py`, `live.py` (request path, gate), `adapter.py` (runner, isolation), `cli.py` |
| Methods | static reading; deterministic hooks that inject a concurrent action at an exact point (no timing races); temporary trees with real Windows junctions; synthetic adversarial inputs with watchdogs; `tracemalloc`; A/B comparisons in one process; a full suite run with a recording decoy `flagsmith.cmd` and the real CLI removed from PATH |

## C. Threat model

| Area | Assets | Attacker (in scope) | Controls (verified below) | Residual |
|---|---|---|---|---|
| Untrusted repository source/config | verdict integrity | authors repository content | lexical map, RF000 UNKNOWN for unread/ambiguous/oversized input, hostile JSON handling | heuristic rules; JSX coarse |
| Patch apply/undo | user files, backups | concurrent process with write access inside the repository; ordinary concurrent editors (IDE autosave) | path validation, pinning (Windows), verification before write, fingerprint checks, backup integrity | µs window before `os.replace`; POSIX unpinned |
| Windows paths/junctions/symlinks | files outside the repository | plants junctions/symlinks inside the repository | lstat redirect checks, pinning, `realpath` containment | real symlinks untested here (privilege) |
| Human approval | consent | non-interactive input | TTY required, explicit `y`, approval bound to displayed `Patch` objects | — |
| CLI/subprocess | credentials, host | repository-planted executables or config | absolute-PATH resolution, executable location checks, isolated cwd/env, `shell=False` | CLI-internal behaviour unverified |
| API destination/secrets | credentials | redirection via config | constant `API_URL`, routing env removed, live mode disabled, redaction | **UNVERIFIED** (CLI precedence, redirects) |
| Scanner resources | availability | hostile large inputs | 1 MB read limit, bounded parsing, budgets, bounded evidence | memory ~1.8 KB per finding |
| Test isolation | protected data | — | tmp_path only; decoy CLI run | — |

An attacker who can already write inside the repository could edit the target files directly. Defences in this area therefore aim at not writing **outside** the repository and not losing or misreporting data, rather than at stopping that attacker from changing repository files.

## D. Verification matrix

| Property | Method | Observed | Status |
|---|---|---|---|
| Writes never leave the repository (junction/dir swap of target or backup chain) | harness S1–S3 + pinning tests | refused, rolled back, outside unchanged | PASS (Windows) |
| Junction in target path refused before backup | `test_target_through_an_in_repository_junction_is_refused_before_any_backup` | before: refused only at write after a backup; after: refused first, no `.referee` | PASS (fixed P15-04) |
| Concurrent edit not overwritten/lost during apply | harness S4/S5 + 3 tests | before: overwritten / lost with success; after: refused, edit kept | PASS (fixed P15-01/02; µs residual) |
| Rollback never overwrites a concurrent edit | `test_rollback_does_not_overwrite_...` | before: edit replaced; after: kept, reported, backup kept, `undo --force` recovers | PASS (fixed P15-06) |
| Undo verifies backup integrity; `--force` cannot bypass | harness S6 + 2 tests | before: tampered backup restored; after: refused (both modes) | PASS (fixed P15-03) |
| Stale approval / deleted target / repeated undo | S7–S9 | refused / refused / second undo "No backups" | PASS |
| Pinned handles released on exception; file in chain refused | S10/S11 | renamable afterwards; `_Relocated` | PASS |
| Piped/unattended approval refused | demo step 4 + tests | exit 2, file unchanged | PASS |
| Scanner line = edited line (LF, CRLF, BOM, \f, U+2028, U+0085, Unicode, 300 KB line) | Batch B probe + 5 tests | before: wrong line (RF006 after exit; RF002 neighbour), IndexError on lone CR; after: exact line, endings/BOM kept; lone CR → no patch | PASS (fixed P15-05) |
| Malformed/UTF-16/empty files | Batch B probe | RF000 UNKNOWN / no findings, no crash | PASS |
| Ambiguity never yields PASS | adversarial suite (0 PASS in 12 categories) + lexer/robustness tests | 0 PASS | PASS |
| Resource bounds | §G | linear; memory linear in findings | PASS (informational memory note) |
| Live mode refuses before any process | tests `test_real_live_requests_are_refused_with_no_override`, `test_cli_experiment_is_disabled_with_zero_launches` | refused, 0 launches | PASS |
| No Flagsmith CLI executed by the suite | decoy run | identical result, decoy never invoked | PASS |
| One subprocess site, no shell, no network libraries in REFEREE | static sweep | `adapter.py:369`, list args, `shell=False`; no urllib/requests/socket/eval/pickle | PASS |
| API destination isolation (CLI URL precedence, user settings, redirects, success-response origin) | static + help text only | cannot be established offline | **UNVERIFIED** |
| Secret redaction | existing redaction tests (pass); secret scan of files and artefacts | only synthetic test credentials | PASS (synthetic) |
| Real symlink handling | 9 tests need privilege | skipped (WinError 1314); 25 junction tests + synthesized `S_IFLNK` check | PARTIAL |
| POSIX/macOS | — | not available | UNVERIFIED |

## E. Findings register

| ID | Sev. | Where | Reproduction (before fix) | Root cause | Fix | Regression test |
|---|---|---|---|---|---|---|
| P15-01 (pre) | Medium | `approval.apply_patches` | edit after the stale-approval check (hook on `_ensure_tree`) → target overwritten by the patch | target re-read for the backup without re-verification | back up exactly the bytes verified against the approved sha | `test_edit_between_approval_check_and_backup_is_refused_not_overwritten` |
| P15-02 (pre) | Medium | `approval._atomic_write` | edit after the backup (hook on `_atomic_write`) → edit in neither target nor backup; success reported | no check between backup and replace | re-check target sha under pinning immediately before `os.replace`; refuse + roll back | `test_edit_after_backup_before_replace_is_refused_not_lost`, `test_edit_to_an_earlier_file_...` |
| P15-03 (pre) | Low | `approval.undo_last` | tamper backup → undo restored it, also with `--force` | backup content never compared to `sha_before` | refuse unless backup sha == `sha_before`; `--force` does not override | `test_undo_refuses_a_backup_that_does_not_match_the_recorded_original[default/force]` |
| P15-04 (pre) | Low | `approval._safe_target` | target through in-repo junction → backup made, then refused at write | `Path.is_symlink()` is False for junctions | lstat-based `_is_redirect` per component | `test_target_through_an_in_repository_junction_is_refused_before_any_backup` |
| P15-05 (pre) | Medium | `scanner.Source`, `patches.build_patches` | \f/U+2028/U+0085 before a finding → RF006 flush inserted after `process.exit`, RF002 edited `echo done`; lone CR → `IndexError` | `splitlines()` vs `split("\n")` numbering | `Source.lines = text.split("\n")`; no auto-patch for files with lone CR | 5 tests in `test_scanner_robustness.py` |
| P15-06 (post) | Medium | `approval.apply_patches` rollback | user edits file 1 after REFEREE patched it, file 2 fails → rollback replaced the edit | rollback restored without checking current content | restore only if content == what REFEREE wrote; otherwise report, keep backup for `undo --force` | `test_rollback_does_not_overwrite_an_edit_made_after_referee_wrote_the_file` |
| P15-T1 (post) | Test | `test_scanner_robustness` evidence test | 23.2 s > 20 s | wall-clock measured under `tracemalloc` (~3× overhead) | time and memory measured in separate scans; same bounds | — |
| P15-T2 (post) | Test | `test_lf002_is_linear_on_hostile_input` | failed in two loaded full runs (3.6 s > 2 s); 1.4 s isolated; no order dependence; A/B showed no P15-05 regression | fixed 2 s bound with thin margin, load-sensitive | load-insensitive linearity check (¼ vs full size, ratio < 7, measured linear max 4.1) + 15 s ceiling; verified to fail on a simulated dominant quadratic. **Trade-off:** a quadratic part below ~half the runtime at 1 MB may pass | — |
| I-1 | Info | scanner memory | 960 KB unterminated comment: 127.1 MB peak | 56,477 findings × ~1.8 KB (constant per finding; 132× input at 240 and 960 KB) | none (linear; demo inputs are < 1 KB) | — |
| I-2 | Info | `cli adapter-check` | runs the real `flagsmith --version` (unauthenticated) | by design | not executed this phase; whether `--version` contacts the network is unverified | — |

## F. Test results

| Run | Interpreter | Collected | Passed | Failed | Errors | Skipped | xfailed | Deselected | Time | Exit |
|---|---|---|---|---|---|---|---|---|---|---|
| Baseline (pre-fix code) | C:\Python314 / pytest 9.0.2 | 677 | 667 | 0 | 0 | 10 | 0 | 0 | 34.3 s | 0 |
| Final run 1 (post) | same | 691 | 679 | **2** | 0 | 10 | 0 | 0 | 102.8 s | 1 |
| Final run 2 (post) | same | 691 | 680 | **1** | 0 | 10 | 0 | 0 | 116.4 s | 1 |
| **Final run 3 (after P15-T2)** | same | **691** | **681** | **0** | **0** | **10** | **0** | **0** | **71.7 s** | **0** |
| Decoy-CLI run (real CLI and `.venv` off PATH) | same | 691 | 681 | 0 | 0 | 10 | 0 | 0 | 64.7 s | 0 |

- **Runs 1–2:** the failures were the wall-clock tests P15-T2 and the 30k-call full scan (10.6 s > 10 s in run 1). The whole suite ran at 3–3.4× the baseline time, and a CPU reference loop drifted 1.06 → 1.43 s within a minute. In isolation those cases take 1.40 s and 2.82 s.
- **The full-scan test was not changed;** it passed in runs 2–4 (2.5 s in run 3).
- **Skips:** 9 symlink tests (need Developer Mode or admin rights) and 1 POSIX-only test.
- **Other checks:** all 27 source and test files compile with warnings as errors, with no control characters, CRLF or tabs. No static-analysis tool is installed (none was installed).

## G. Performance results (current code, C:\Python314, loaded machine)

| Input (single file) | 120 KB | 240 KB | 480 KB | 960 KB | Peak MB | Outcome |
|---|---|---|---|---|---|---|
| Unclosed calls | 1.26 s | 1.41 s | 2.03 s | 4.18 s | 3.9 | RF000 "Analysis incomplete", 0 PASS |
| Deeply nested parens | 1.73 s | 3.67 s | 7.89 s | 13.63 s | 9.4 | 0 PASS |
| Unterminated block comment | 2.14 s | 4.28 s | 9.83 s | 23.93 s | 127.1 | RF000 ambiguous, 0 PASS |
| Template literals | 1.26 s | 3.79 s | 6.89 s | 9.01 s | 15.2 | 0 PASS |
| Regex literals | 0.83 s | 1.63 s | 3.57 s | 9.41 s | 7.7 | 0 PASS |
| Fake calls in comments | 0.41 s | 0.56 s | 2.22 s | 2.74 s | 4.7 | 0 PASS |

All 12 categories (full table in the session scratch) gave 0 PASS. Single runs were noisy under load, so the per-doubling ratios reached 3–4. **Best-of-3 at 240 KB vs 960 KB (4× input)** gave 1.70× (comparison chain), 4.05× (templates), 4.21× (fake calls in comments), 5.13× (regex literals) and 4.37× (nested parens), consistent with linear growth.

The 960 KB times are 2–3× the Phase 1.4.3 measurements of the same code on a less loaded machine. Memory: ~1.8 KB per finding; the peak is 132× the input for the worst (finding-dense) case.

## H. File change register

| File | Status | Purpose |
|---|---|---|
| `src/referee/approval.py` | Modified (25,662 → 28,254 B) | P15-01/02/03/04/06 |
| `src/referee/scanner.py` | Modified (58,515 → 58,930 B) | P15-05 (`Source.lines`) |
| `src/referee/patches.py` | Modified (2,763 → 3,134 B) | P15-05 (no patch for lone-CR files) |
| `tests/test_apply_integrity.py` | Created | P15-01/02/03/04/06 regression tests |
| `tests/test_scanner_robustness.py` | Modified (6,039 → 9,041 B) | P15-05 tests; P15-T1 |
| `tests/test_live_experiment.py` | Modified (52,931 → 53,838 B) | P15-T2 |
| `README.md` | Modified | concurrent-edit, backup-integrity, junction and line-numbering behaviour |
| [`phase-1.5-checkpoint.md`](../development/phase-1.5-checkpoint.md) | Created | durable resume checkpoint |
| [`phase-1.5-security-review.md`](phase-1.5-security-review.md) | Created | this report |

Fixtures were not modified (hashed before/after the demo). No earlier report was changed.

## I. Offline demo qualification

The demo ran on a disposable copy of the synthetic `fixtures/live_experiment`, with `C:\Python314` and `PYTHONPATH=src`; REFEREE is not installed in that interpreter, so this tree's code ran.

| Step | Exit | Result |
|---|---|---|
| scan | 1 | RF003 FAIL at `src/checkout.js:13` |
| verdict | 1 | INVALID |
| fix (dry run) | 0 | diff shown, file unchanged |
| fix --apply, piped input | 2 | refused, file unchanged |
| fix --apply, explicit `y` (scripted terminal, as in the tests) | 0 | patched |
| re-scan | 0 | no RF003 FAIL |
| undo | 0 | byte-for-byte restoration |

- **Unrelated files:** every other file in the copy is identical to before the apply.
- **Original fixtures:** all 5 trees are unchanged.
- **Live audit:** `referee experiment` was not invoked against the real CLI; its refusal is proven by tests. The fixture is synthetic, not a real application.

## J. Remaining limitations

- **API destination isolation: UNVERIFIED.** CLI URL precedence, user-level settings, redirects and the origin of successful responses can't be established offline. Live mode is disabled with no override.
- **P15-02 residual:** an edit landing between the final fingerprint check and `os.replace` (sub-millisecond) is not detected. Holding the target open to deny writers also blocks REFEREE's own `os.replace` (measured), so closing it would need a handle-based rename.
- **JSX:** any closing tag or quote in JSX text makes the rest of the file ambiguous: RF000 UNKNOWN, and its lexing-dependent PASS findings become UNKNOWN.
- **Windows symlinks:** real symlink creation and resolution are untested (privilege). The evidence is indirect: junction tests plus a synthesized `S_IFLNK` check.
- **POSIX/macOS:** no directory pinning there (the Phase 1.3 race residuals apply), and the platforms are unverified.
- **Python versions:** only 3.14.3 was used. Python 3.10–3.13 is unverified, and the tests need 3.12+ (`Path.is_junction`).
- **Large hostile inputs:** memory is linear in the number of findings (~130 MB for a 1 MB finding-dense file). Times of up to ~24 s were measured for 960 KB on a loaded machine.
- **Timing tests:** the linearity test trades sensitivity to small quadratic components for load robustness (P15-T2).
- **No real application repository** has been audited; all fixtures are synthetic.

**Final status: READY FOR OFFLINE DEMO.** The evidence: a clean final suite (0 failures and 0 errors with the permitted interpreter, plus the decoy run), six reproduced defects fixed with regression tests, the demo reproduced end to end offline, and live mode refusing with zero process launches. This is not a production-readiness claim.
