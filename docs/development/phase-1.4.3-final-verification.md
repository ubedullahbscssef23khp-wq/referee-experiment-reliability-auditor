# REFEREE — Phase 1.4.3 Final Verification

> **Archived engineering record (Phase 1.4.3).** Moved from the repository root (`PHASE_1_4_3_FINAL_VERIFICATION.md`) during the Phase 1.7 publication preparation. Edits for publication only: local paths normalised (`<repo>` = the project checkout, `<demo-repo>` = a separate local demo repository that is not part of this project), the synthetic live-audit fixture renamed `fixtures/live_experiment` (its old name contained a development experiment ID), and references to other reports pointed at their new locations. Findings, results and numbers are unchanged. For the current status see the [README](../../README.md) and the [documentation index](../README.md).

Date: 2026-11-28 · Scope: offline only (no Flagsmith requests, no events, no cloud changes) · Repository: `<repo>` (not a Git repository: file changes below are from a recorded size/timestamp inventory, not a Git diff).

**Release recommendation: READY FOR OFFLINE DEMO.** Not production-ready. Live mode remains disabled.

---

## 1. Initial baseline

| Item | Value |
|---|---|
| Interpreter | `<repo>\.venv\Scripts\python.exe` — Python 3.14.3 |
| pytest / pydantic | 9.2.0 / 2.14.4 |
| Package | `referee 0.1.0`, editable install resolving to `<repo>\src` |
| Test config | `testpaths = ["tests"]`, `pythonpath = ["src"]` |
| Command | `.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider -rfEsx --tb=short` |
| Collected | 660 |
| Result | **649 passed, 0 failed, 0 errors, 10 skipped, 1 xfailed** — exit 0, 28.6 s |

The previously reported `633 passed, 1 failed, 30 errors` did **not** reproduce under the project venv. It came from a system interpreter (pytest 9.0.2, REFEREE not installed). Both causes were investigated rather than dismissed (§2).

## 2. Reproduced failures and root causes

| # | Item | Class | Reproduction / evidence | Root cause | Affects users? |
|---|---|---|---|---|---|
| 1 | 30 errors: `ValueError: the environment variable is longer than 32767 characters` | **B — test defect** (portability) | `PYTEST_CURRENT_TEST` code is identical in pytest 9.0.2 and 9.2.0; longest node id is **1,200,101** chars under 9.0.2 vs **156** under 9.2.0 | pytest 9.2.0 added `parametrize_long_str_id_strategy` (values > 100 chars shortened). Two parametrized tests used multi-kilobyte hostile inputs as auto-generated ids, which pytest < 9.2 embeds in full; on Windows the env-var value then exceeds 32,767 chars. | No — test suite only |
| 2 | `test_end_to_end_subprocess_exit_codes` exit codes `(1,1,1)` | **C — test-environment defect** | Child process: `No module named referee`; with `PYTHONPATH=src` the same commands give `(0,1,2)` | The test assumed REFEREE is installed in the running interpreter (true for the documented `pip install -e .[dev]` setup); it would also silently test a stale installed copy. | No |
| 3 | Backup-file creation race (Phase 1.3 strict xfail) | **A — product defect** (low severity) | Swap of `.referee/backups/<id>/files/src` for a junction during the open | Path-based open: the swap happened after REFEREE's last check; REFEREE detected it before writing, but an **empty** file was created outside the repository. | Only with a concurrent writer inside the repository |
| 4 | Target replace race | **A — product defect** | During `os.replace` a process moved `src/` outside and left a junction: `apply_patches` returned `['src/checkout.js']` (**success**) while the patched file was written to `outside/src/checkout.js` | `_atomic_write`, `_restore` (rollback, undo) and `_replace_in` were temp-file + path-based `os.replace` with no protection after verification. The README wrongly claimed such a swap "can only move REFEREE's own just-verified file". | Only with a concurrent writer inside the repository |
| 5 | `MemoryError` (7 GB peak) / super-linear scan on a single-line file with many findings | **A — product defect** | 120 KB unterminated-comment input: 7,065 findings carrying **847 million** evidence characters (7,056× file size); 480 KB took 24.9 s; 960 KB raised `MemoryError` | `Source.snippet()` returned the whole source line; on minified (single-line) code every finding copied the entire file. | Yes — minified bundles |
| 6 | `RecursionError` / `ValueError` / `AttributeError` escaping `scan()` | **A — product defect** | Deeply nested or over-long-integer JSON in `package.json`, `package-lock.json` or an installed package's `package.json`; `package-lock.json` = `[]` | Only `JSONDecodeError` (plus `KeyError`/`TypeError` in one place) was caught. | Yes — hostile or corrupt manifests crash the scan |
| 7 | PASS from a lexically ambiguous span | **A — product defect** (introduced by the previous patch) | In a file where the lexer loses sync, RF003 "Event/metric match" and RF006 "Events flushed" were PASS based only on calls after the loss of sync | Calls in AMBIGUOUS spans were kept as code (with a file-level RF000 UNKNOWN) but their PASS findings were not downgraded. The verdict was already "incomplete", so no positive verdict resulted. | Finding-level overconfidence |
| 8 | 9 skips: symlink tests | **D — platform limitation** | `WinError 1314`: creating symlinks needs Developer Mode or admin rights (a system change, not authorized) | — | — |
| 9 | 1 skip: `test_posix_script_is_found_and_run` | **D — platform limitation** | `skipif(WIN)` | POSIX-only behaviour | — |

Leads from earlier phases re-checked and **not** reproduced as current defects: scanner line-counting and LF002 regex complexity (bounded; §6).

## 3. Repairs implemented

| # | Repair |
|---|---|
| 1 | Explicit, descriptive `ids=` for `test_redaction_is_linear_on_hostile_input` (each case's existing name) and `test_undo_with_malformed_manifest_is_a_clean_error`. Test inputs unchanged. |
| 2 | The CLI exit-code test now sets the child's `PYTHONPATH` to this source tree and asserts the child imports `referee` from it. Exit-code assertions unchanged. |
| 3, 4 | `approval._pinned_dirs(root, directory)`: on Windows, every directory from the repository root down to the written directory is opened with `FILE_LIST_DIRECTORY` and share mode READ\|WRITE (no DELETE), with `FILE_FLAG_OPEN_REPARSE_POINT`, for the whole open/write/replace, and each component is verified to be a real directory inside the repository. Applied to `_write_new` (backups, manifest), `_atomic_write` (patched targets), `_restore` (rollback and undo; both the target and the backup chain) and `_replace_in`. Measured first: an attribute-only handle does **not** block deletion (exempt from share checks), so `FILE_LIST_DIRECTORY` is required. `_verify_created` remains as the second layer. Standard library only (`_winapi`). |
| 5 | `Source.snippet()` returns a bounded excerpt (`MAX_EVIDENCE_CHARS = 240`, explicitly marked as truncated) using only bounded slices; line numbers unchanged. |
| 6 | The three JSON parses catch `ValueError`, `RecursionError` (and `AttributeError`/`TypeError` for the lockfile): a bad `package.json` becomes the existing RF000 "Path not read" UNKNOWN; an unusable lockfile yields no locked version. |
| 7 | `scan()` post-pass `_distrust_ambiguous_pass`: in a lexically ambiguous file, PASS findings of the lexing-dependent rules (RF003–RF006, LF001, LF002) at or after the ambiguity start line, with no line, or aggregated across files, become UNKNOWN with the reason. PASS before that line is kept. FAIL/WARNING unchanged. |

## 4. Regression tests added (each failed before its fix)

| File | Tests | Before the fix |
|---|---|---|
| `tests/test_suite_portability.py` | collects the suite with `parametrize_long_str_id_strategy=legacy` and asserts every `PYTEST_CURRENT_TEST` value fits 32,767 chars | failed, naming exactly the two tests |
| `tests/test_backup_boundary.py` | `..._cannot_be_swapped_while_the_backup_file_is_created` (replaces the strict xfail), `..._cannot_be_moved_during_the_atomic_replace`, `..._cannot_be_moved_during_undo`, `test_pinned_directories_cannot_be_removed_or_renamed`, `test_pinning_refuses_a_junction_on_the_path`; the attacker is modelled as a separate process whose failure never raises into REFEREE | all failed; also re-run with pinning disabled by a throwaway plugin: the three race tests fail again |
| `tests/test_backup_boundary.py` | `test_race_at_open_is_detected_and_no_content_escapes` now tests the second layer on its own (pinning disabled, as on POSIX) | passes with and without pinning, as intended |
| `tests/test_scanner_robustness.py` | bounded evidence (unit + 480 KB single-line scan with memory/time bounds); ambiguous-tail PASS → UNKNOWN and its unambiguous control; hostile `package.json` (2), `package-lock.json` (4), installed `package.json` (2) | 11 of 12 failed; the control passed before and after |
| `tests/test_paths_and_cli.py` | child-process origin assertion | — (environment control) |

## 5. Final full-suite result

| Item | Value |
|---|---|
| Interpreter / Python / pytest | `<repo>\.venv\Scripts\python.exe` / 3.14.3 / 9.2.0 |
| Command | `.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider -rfEsx --tb=short` |
| Collected | **677** |
| Result | **667 passed, 0 failed, 0 errors, 10 skipped, 0 xfailed, 0 deselected** — exit 0, 31.9 s (run after the final source modification) |
| Skips | 9 × symlink creation not permitted (WinError 1314); 1 × POSIX-only test |
| Cross-check | The formerly erroring cases pass under the system pytest 9.0.2 as well (21/21 selected); the CLI exit-code test passes under the system interpreter without REFEREE installed. |

Compile check: all 26 source and test files compile with warnings treated as errors; no control characters, CRLF or tabs.

## 6. Performance measurements

Full `scan()` per input; single synthetic file written as exact bytes; 60 s watchdog; peak memory by `tracemalloc` at the largest size; growth = largest time ratio per doubling.

| Input (adversarial) | 120 KB | 240 KB | 480 KB | 960 KB | Growth / doubling | Peak MB | Outcome at 960 KB |
|---|---|---|---|---|---|---|---|
| Thousands of unclosed calls | 0.37 s | 0.62 s | 1.11 s | 2.15 s | 1.94 | 3.9 | RF000 "Analysis incomplete" UNKNOWN, 0 PASS |
| Deeply nested parentheses | 1.13 s | 2.05 s | 3.89 s | 7.67 s | 1.97 | 9.4 | 0 PASS |
| Deeply nested brackets | 0.09 s | 0.15 s | 0.27 s | 0.51 s | 1.89 | 1.9 | 0 PASS |
| Long comparison chain | 0.16 s | 0.30 s | 0.61 s | 1.18 s | 2.00 | 5.0 | 0 PASS |
| Malformed strings | 0.10 s | 0.17 s | 0.33 s | 0.62 s | 1.99 | 6.7 | RF000 "Lexical analysis ambiguous" |
| Unterminated block comment | 0.95 s | 1.72 s | 3.46 s | 6.81 s | 2.01 | 127.1 | RF000 ambiguous, 0 PASS — **before the fix: 3.4 / 16.4 / 24.9 s, then MemoryError (7 GB)** |
| Template literals | 0.44 s | 0.86 s | 1.72 s | 3.41 s | 2.00 | 15.2 | 0 PASS |
| Regex literals | 0.31 s | 0.64 s | 1.25 s | 2.39 s | 2.06 | 7.7 | 0 PASS |
| Fake Flagsmith calls in comments | 0.15 s | 0.25 s | 0.49 s | 0.97 s | 1.99 | 4.7 | 0 PASS |
| Fake instrumentation in strings | 0.16 s | 0.30 s | 0.54 s | 1.07 s | 2.00 | 4.5 | 0 PASS |
| Ambiguous JSX text | 0.38 s | 0.79 s | 1.56 s | 2.82 s | 2.06 | 13.7 | RF000 ambiguous; its PASS findings at/after the ambiguity are UNKNOWN |
| Deeply nested `package.json` | 0.04 s | 0.04 s | 0.04 s | 0.04 s | ~1 | 1.9 | RF000 "Path not read" — **before: RecursionError** |

All measured growth is ≈ 2× per doubling (linear) up to the 1 MB per-file read limit. The slowest case is deeply nested parentheses at 7.7 s per 960 KB file (linear, Python-level character loop). No indefinite scan was observed.

## 7. Security and scope verification

| Property | Evidence |
|---|---|
| Live mode disabled | `test_real_live_requests_are_refused_with_no_override`, `test_cli_experiment_is_disabled_with_zero_launches`, `test_the_removed_override_flag_is_rejected` (pass) |
| No API request, no event, no cloud change | No live command run in this phase. The full suite was re-run with the real CLI's directory removed from PATH and a recording decoy `flagsmith.cmd` first on PATH: identical result (667 passed, 10 skipped), **decoy never invoked**. |
| No secret exposed | Secret-pattern scan of all source/test files, README and every output/JUnit artefact: only the synthetic credentials used as redaction-test inputs. |
| No protected path accessed | `flagsmith.json`, `_restore` and `<demo-repo>` were not read, listed or modified in this phase. |
| No approval bypass | Demo step 4 (piped stdin → refused, exit 2, file unchanged); approval tests pass. |
| No path traversal / symlink / junction escape | 25 junction-based tests; new pinning tests; synthesized `S_IFLNK` classified as a redirect by both redirect checks. |
| Incomplete analysis cannot be positive | RF000 "Analysis incomplete"/"Lexical analysis ambiguous" tests; ambiguous-PASS downgrade test; verdict `evidence_basis = incomplete`. |
| FAIL non-overridable; UNKNOWN/WARNING never positive | `test_accept_cannot_turn_fail_into_pass`, verdict-matrix tests (pass). |

**Offline demo** (disposable copy of `fixtures/live_experiment`; original fixture trees hashed before/after — identical): `scan` → RF003 FAIL at `src/checkout.js:13` (exit 1) · `verdict` → INVALID (exit 1) · `fix` dry run → diff, file unchanged (exit 0) · `fix --apply` through a pipe → refused (exit 2) · `fix --apply` with a human `y` (scripted terminal, as in the tests) → patched (exit 0) · re-scan → no RF003 FAIL (exit 0) · `undo` → restored byte-for-byte (exit 0). `referee experiment` was intentionally not invoked against the real CLI; its refusal is proven by the tests above.

## 8. Remaining limitations

- **API destination isolation is UNVERIFIED**; live mode is disabled with no override. The live audit is demonstrated only with recorded responses in tests.
- **JSX**: the lexer is not a JavaScript parser. Any JSX closing tag (`</p>`) or quote in JSX text makes the rest of the file ambiguous, so most `.jsx`/`.tsx` files get an RF000 UNKNOWN and their lexing-dependent PASS findings become UNKNOWN (conservative, but noisy for React code).
- **POSIX/macOS**: directory pinning is Windows-only; there, the Phase 1.3 race residuals still apply (verification-before-write remains). These platforms are not verified at all.
- **Symlinks**: real symlink creation/resolution is untested on this machine (privilege); evidence is indirect (§7).
- An attacker with write access inside the repository can still delete files inside pinned directories, which makes REFEREE's write fail and roll back (no redirection).
- Python 3.10–3.13 not verified (`requires-python >= 3.10`; tests use `Path.is_junction`, 3.12+).
- No real application repository has been audited; fixtures are synthetic.

## 9. Files created and modified (this phase)

| File | Created / Modified | Reason |
|---|---|---|
| `src/referee/approval.py` | Modified (21,864 → 25,662 B) | Directory pinning for every open/write/replace; docstring corrected |
| `src/referee/scanner.py` | Modified (55,951 → 58,515 B) | Bounded evidence excerpts; hostile-JSON handling; ambiguous-PASS downgrade |
| `tests/test_adapter_platform_security.py` | Modified (19,967 → 20,274 B) | Explicit test ids |
| `tests/test_backup_boundary.py` | Modified (27,809 → 32,026 B) | Explicit test ids; race regression tests replacing the strict xfail; second-layer test isolated |
| `tests/test_paths_and_cli.py` | Modified (10,338 → 10,979 B) | Controlled child-process environment |
| `tests/test_suite_portability.py` | Created | Test-id length regression test |
| `tests/test_scanner_robustness.py` | Created | Evidence, hostile JSON and ambiguity regression tests |
| `README.md` | Modified | Concurrency section corrected; suite status; evidence excerpts; JSX limitation; symlink evidence |
| [`phase-1.4.3-final-verification.md`](phase-1.4.3-final-verification.md) | Created | This report |

Line endings were verified unchanged (LF) for every modified file by reconstructing original sizes. No previous report was overwritten or deleted.

## 10. Release recommendation

**READY FOR OFFLINE DEMO.** The clean test gate is met under the project virtualenv: 0 failures, 0 errors, every skip explained, no expected failures, nothing deselected. Five product defects found in this phase are fixed with regression tests. **Not production-ready:** live mode is disabled pending destination verification, JSX handling is coarse, and POSIX/macOS and real repositories are unverified.
