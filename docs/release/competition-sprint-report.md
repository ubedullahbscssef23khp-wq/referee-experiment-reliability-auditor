# Competition sprint report (Track 02)

Dates: 2026-11-29 (sprint and completion pass). Baseline and gap analysis: [competition-baseline.md](competition-baseline.md).

> **Historical, pre-publication assessment.** The verdict, scorecard, evidence and risks below record the state *before* the repository was published. They are kept unchanged as evidence. Several items have since been resolved (CI, publication, the real-account snapshot, the demo recording). The current state is in [Final publication and submission status — 2026-11-29](#final-publication-and-submission-status--2026-11-29) at the end of this file.

## Verdict: READY WITH CONDITIONS
**Ready:** the primary workflow works end to end. It is backed by tests, a repeatable scripted demo check and a clean install of the publication files:
- Flagsmith configuration (snapshot) drives the audit;
- evidence-backed findings and a verdict;
- a proposed fix and explicit human approval;
- safe apply, then rescan, report and undo.

**Conditions** (all need the maintainer):
- Git initialisation and GitHub publication: approval;
- the first CI run;
- the demo video;
- the submission form.

**Unverified items:**
- a snapshot from a real Flagsmith account;
- direct live mode, which stays disabled;
- human time-saving.

## Track 02 scorecard
| Criterion | Status | Evidence | Remaining issue |
|---|---|---|---|
| Tool that works with Flagsmith | PARTIAL | Snapshot audit with strict validation. Changing only the Flagsmith metric changes the verdict (`test_changing_the_flagsmith_metric_changes_the_finding`); irrelevant changes don't (`test_snapshot_variants`) | Exercised only with synthetic data |
| CLI/API integration | PARTIAL | Consumes official `flagsmith api … -X GET` output; prints the exact capture commands | REFEREE does not run the CLI itself; the CLI was not re-run for this release |
| Direct live mode | BLOCKED | Disabled; destination-policy and loopback tests pass | Needs the isolated verification in `docs/security/live-cli-verification-request.md` |
| End-to-end workflow | PASS (offline, synthetic) | `demo/verify_demo.py` passes and is repeatable (`test_demo_journey_passes_and_is_repeatable`) | — |
| Human approval | PASS | Reject, malformed answer, end of input, non-TTY and piped input change nothing; a stale approval is refused and the user's edit is kept | — |
| Safe change application | PASS (Windows) | Integrity and race suites; repeat apply; undo refuses to discard later user edits | POSIX path never executed |
| Time saved | PARTIAL | Benchmark: 13/13 seeded defects, 0 unexpected FAIL/WARNING; the benchmark exits 1 on regression (tested) | No human timing |
| Clear output | PASS | Snapshot banner with capture age, provenance tags, `NOT A CLEAN AUDIT`, before→after rescan, Markdown report | — |
| Reproducible demo and README | PASS | All README commands re-run from a clean install of the candidate files | — |
| Publication preparation | BLOCKED | 89 candidate files (after the RF003 work and `.gitattributes`), including the MIT `LICENSE`, staged identically in a disposable repository; ignore, secret, ID and path scans clean | Publication approval |
| Demo video | NOT VERIFIED | Script, commands, expected output and backup plan ready | Not recorded |

## Defects found and fixed in the completion pass
| Id | Defect | Reproduced by | Fix | Regression test |
|---|---|---|---|---|
| D1 | `experiment --json --report` printed `Report written: …` on stdout, so the output was no longer valid JSON | Parsing stdout failed with `JSONDecodeError` | In JSON mode the message goes to stderr | `test_json_output_stays_valid_with_report` |
| D2 | Snapshot files were checked with `lstat`, then opened by path; a swap in between would be read | A simulated swap test that failed before the fix | After opening, the handle's volume, file id, type and link count must match the checked file; otherwise `isolation` | `test_file_swapped_after_check_is_not_read` |

**Added for the brief's edge cases:**
- **Snapshot handling:** extra and irrelevant fields, a metric without an event, duplicate keys, an errored warehouse, five relationship mismatches, and the capture-age display.
- **Integrity and the CI gates:** stale approval, undo after later edits, demo repeatability, and the benchmark regression exit code.

## Changes in the sprint
- **Created:**
  - code: `src/referee/snapshot.py`, `src/referee/report.py`;
  - tests: `tests/test_snapshot_workflow.py` (51), `tests/test_demo_and_benchmark.py` (4);
  - demo: `demo/shop/*`, `demo/flagsmith-snapshot/*`, `demo/reset_demo.py`, `demo/verify_demo.py`;
  - benchmark: `benchmark/run_benchmark.py`, `benchmark/README.md`;
  - docs: `docs/flagsmith-snapshot.md`, `docs/security/live-cli-verification-request.md`, `docs/release/competition-baseline.md`, this report;
  - submission: `submission/README.md`, `submission/demo-video-script.md`;
  - working notes (not published): `FINAL_COMPLETION_REPORT.md`, `MANUAL_FINAL_ACTIONS.md`.
- **Modified:**
  - `src/referee/cli.py`: snapshot mode, report, rescan, exit code after apply, output clarity, D1;
  - `src/referee/live.py`: snapshot provenance and relabelling;
  - `tests/test_live_experiment.py`: the exit-code assertion and a synthetic experiment name;
  - `README.md`, `SECURITY.md`, `docs/README.md`, `docs/architecture/reference.md`, `.gitignore`, `.github/workflows/tests.yml` (demo and benchmark steps).
- **Deleted:** none.

## Test evidence (interpreter `C:\Python314\python.exe`, CPython 3.14.3, pytest 9.0.2, Windows 10)
| Check | Result |
|---|---|
| Baseline before the sprint | 792 collected, 780 passed, 0 failed, 12 skipped, exit 0 |
| Baseline at the start of the completion pass | 826 collected, 814 passed, 0 failed, 12 skipped, exit 0 (project and candidate copy) |
| End of the completion pass (historical) | 847 collected, 835 passed, 0 failed, 12 skipped, exit 0 |
| Current, after the RF003 correctness and Phase 2.2 reliability fixes | 943 collected, 931 passed, 0 failed, 12 skipped, exit 0 |
| Final, candidate copy | see `FINAL_COMPLETION_REPORT.md` §D (same counts required) |

The 12 skips: 11 symlink tests (WinError 1314: no Developer Mode or admin rights) and 1 POSIX-only shim test.

## Remaining risks
- Real-account snapshots are unverified. Live mode is disabled.
- Only Windows 10 + Python 3.14 has run the suite. CI has not run.
- The scanner is heuristic, and JSX is largely UNKNOWN.
- An incomplete-evidence KEEP RUNNING exits 0. This is documented, and the output prints `NOT A CLEAN AUDIT`.
- The fixture/test feature key `checkout_button_copy` matches a real development flag name. It is not an ID; renaming it is the maintainer's choice.

## Final publication and submission status — 2026-11-29
Each item below was checked on 2026-11-29 against the repository, the public GitHub API, and the local artifacts.

| Item | Status | Evidence |
|---|---|---|
| Repository visibility | **Public** | Anonymous access returns HTTP 200; the API reports `"visibility": "public"` |
| Branch and commits | `main`: `26a6990` (initial release), then `4ec6d4c` (documentation) | `git ls-remote origin refs/heads/main` matched the local `HEAD` |
| CI | **Passed** on every pushed commit: [run #1](https://github.com/ubedullahbscssef23khp-wq/referee-experiment-reliability-auditor/actions/runs/46259452084) on `26a6990`, [run #2](https://github.com/ubedullahbscssef23khp-wq/referee-experiment-reliability-auditor/actions/runs/46260471865) on `4ec6d4c` | `tests` workflow, Windows runner, Python 3.14; conclusion `success` |
| Full test suite (local) | 943 collected, **931 passed, 0 failed**, 12 skipped, exit 0 | CPython 3.14.3; JUnit report. The skips are 11 symlink tests (WinError 1314) and 1 POSIX-only test |
| Demo check | `DEMO CHECK: PASSED`, exit 0 | `python demo/verify_demo.py` |
| Benchmark (synthetic) | 13/13 seeded defects detected, 0 false negatives, 0 unexpected FAIL or WARNING, exit 0 | `python benchmark/run_benchmark.py --repeats 3`. Not a real-world accuracy claim |
| Real-account snapshot | **Verified** (read-only, 5 GET requests); audited against a **synthetic** app | [real-account-and-cli-verification.md](../security/real-account-and-cli-verification.md) |
| Live CLI isolation | **Partial.** Live mode stays disabled | Loopback and keychain checks passed; OS-level egress blocking, real-host redirects and TLS not verified |
| Demo recording | **Recorded locally**, not uploaded: 3 min 9 s, 1920×1080, 30 fps, H.264 + AAC narration (Windows built-in voice) | Recorded with every one of 28 verification gates passing. A frame review shows each stage. Not stored in this repository |
| Private vulnerability reporting | **Not enabled** | The GitHub API reports `"enabled": false`. `SECURITY.md` also offers a fallback |
| Hackathon submission form | **Not submitted** | Submission is the maintainer's action |

**Remaining limitations (unchanged):**
- The scanner is heuristic and covers JS/TS only; JSX gives UNKNOWN.
- The full suite has only been run on Windows with Python 3.14.
- No human time-saving has been measured.
- REFEREE uses deterministic rules, with no AI/LLM features.
- It never changes Flagsmith and never picks a winner.
- It is not production-ready.
