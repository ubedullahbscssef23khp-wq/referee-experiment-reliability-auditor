# REFEREE — Track 02 submission package

**WeMakeDevs × Flagsmith Toggle Wars, Track 02: AI Agents and Feature Flags**

Contents:
- the project description and problem statement;
- the solution and how Flagsmith is central;
- what is demonstrated, and how human approval keeps it safe;
- measured results and test evidence;
- setup, the demo and limitations;
- the submission checklist.

The full documentation is the [project README](../README.md). The video plan is in [demo-video-script.md](demo-video-script.md).

## Project description (for the submission form)
REFEREE is a command-line tool that audits whether a codebase's experiment instrumentation matches the experiment configured in Flagsmith.

**How it works:**
- The developer captures the experiment with the official Flagsmith CLI. REFEREE prints the read-only commands.
- REFEREE compares the repository with that configuration: the flag name, variation keys and values, the metric's event name, the rollout and the warehouse status.
- Each mismatch is reported with the exact file and line, and an engineering verdict is given:
  - INVALID: the data cannot be trusted;
  - KEEP RUNNING: no defect found, so read the result in Flagsmith.
- Where a fix is provably safe, REFEREE shows a diff and applies it only after the developer types `y`.
- It then backs up the original, rescans to confirm the defect is resolved, writes a report, and can undo the change byte for byte.

REFEREE never computes statistics or picks a winner: Flagsmith stays the source of truth for results.

## Problem
Flagsmith computes experiment results from the exposures and events an application sends. Flagsmith cannot see the code, so a one-character mistake silently ruins an experiment, and nothing on the dashboard shows it. Examples:
- an event sent as `Order_Completed` when the metric counts `order_completed`;
- a flag name with a typo;
- `identify` called after the flag is read;
- a script that exits before events are flushed.

Teams discover this weeks later, if at all.

## Solution and architecture
```
Flagsmith CLI (developer runs read-only GETs) ──► snapshot files ──► strict validation (documented schema, no coercion)
repository ──► scanner (RF000–RF006) + Flagsmith correlation rules (LF001–LF002, LF100–LF110) ──► findings ──► verdict
findings ──► diff ──► per-patch human approval ──► verified backup + guarded apply ──► rescan ──► report / undo
```
Deterministic rules make every decision: findings, the verdict, whether a patch is offered, and approval enforcement. There is no language model in the loop, so no evidence, metadata or result can be invented.

## Why Flagsmith is central
Flagsmith's configuration supplies the values that the code checks compare against:
- the flag the code must read (LF001);
- the variation values it may compare with (LF002);
- the event name every `trackEvent` must match (RF003);
- configuration defects (LF101–LF110): variations without keys, metrics not attached, rollout to a missing variation, no warehouse.

**Evidence:** in `tests/test_snapshot_workflow.py`, changing only the Flagsmith metric's event in the snapshot turns the same code from INVALID to KEEP RUNNING.

**Integration path:**
- **In use:** the official Flagsmith CLI's `flagsmith api … -X GET` output, read from files (snapshot mode).
- **Implemented but disabled:** REFEREE running the CLI itself. The CLI's destination and credential handling has not been verified; the approval request is in [live-cli-verification-request.md](../docs/security/live-cli-verification-request.md).

## Features demonstrated (all on the synthetic demo, offline)
| Step | Shown by |
|---|---|
| Audit against Flagsmith configuration, with file/line evidence | `referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot` |
| Missing or invalid Flagsmith data gives no verdict, plus the capture commands | `tests/test_snapshot_workflow.py` (missing, malformed, oversized, error-body, link and hard-link cases) |
| Proposed fix, denied approval, no change | `--apply`, answer `n` |
| Approved fix, safe apply, automatic rescan (INVALID → KEEP RUNNING) | `--apply --report …`, answer `y` |
| Markdown report and byte-exact undo | `--report`; `referee undo` |
| The whole journey, checked automatically | `python demo/verify_demo.py` (ends with `DEMO CHECK: PASSED`) |

## Human approval and safety
- **Approval:**
  - Each patch is shown as a diff and applied only on an explicit `y` in an interactive terminal.
  - Any other answer, piped input or end of input applies nothing.
  - A FAIL can never be accepted away.
- **Integrity:**
  - A patch applies only to the exact content that was approved.
  - A file edited meanwhile is refused, not overwritten.
  - Backups are verified before undo.
  - Symlinks, junctions and hard links are never followed or written through.
- **Snapshot mode isolation:** no process, no network connection, files read only by fixed names, with a size limit, strict validation, and refusal of a snapshot inside the repository.
- **No Flagsmith changes:** REFEREE cannot change Flagsmith. There is no write path, no experiment ending and no rollout.

## Measured results
| Measurement | Result | Method |
|---|---|---|
| Seeded defects detected | 13 / 13 (11 FAIL, 2 heuristic WARNING) | `python benchmark/run_benchmark.py`, 15 synthetic cases |
| False alarms on clean and seeded cases | 0 unexpected FAIL or WARNING | same |
| Machine time per full audit | ≈ 30–60 ms per case on Windows 10 / Python 3.14 | median of 5 repeats per case |
| Manual steps replaced | a 14-step checklist across the dashboard and an editor, against 3–4 capture commands plus 1 audit command | [benchmark/README.md](../benchmark/README.md) |
| Human time saved | **not measured.** A timing protocol is provided | — |

The corpus was written by this project. It shows that the rules work on the patterns they target; it does not show real-world accuracy.

## Setup and run
```bash
python -m pip install -e ".[dev]"
python demo/reset_demo.py
referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot --apply --report demo-work/audit.md
python demo/verify_demo.py
```

## Test evidence (2026-11-29, Windows 10, Python 3.14.3, pytest 9.0.2)
- **Full suite:** `python -m pytest -q -p no:cacheprovider` gives 943 collected, **931 passed, 0 failed, 12 skipped**, exit 0.
  - 11 skips are symlink tests, which need Developer Mode or admin rights.
  - 1 skip is a POSIX-only test.
- **Sprint tests:** the 51 tests in `tests/test_snapshot_workflow.py`, the 4 in `tests/test_demo_and_benchmark.py` the 52 in `tests/test_rf003_correctness.py` and the 44 in `tests/test_rf003_reliability.py` all pass.
- **Demo check:** `python demo/verify_demo.py` prints `DEMO CHECK: PASSED`.
- **CI:** GitHub Actions run #1 (`tests` workflow, offline suite on Windows with Python 3.14) **passed** on commit `26a6990` (2026-11-29).

## Disclosures (state these in the submission and the video)
- **Benchmark:** the 13/13 result comes from a **synthetic** seeded-defect corpus written by this project. It is not real-world accuracy.
- **Real-snapshot audit:** the Flagsmith side was a real, read-only snapshot. The application code audited against it was the **synthetic** fixture `fixtures/live_experiment`, not a real application.
- **Tested environment:** only Windows 10 with Python 3.14 has run the full suite: 943 collected, 931 passed, 0 failed, **12 skipped**. The 11 symlink tests need Developer Mode or admin rights, and 1 test is POSIX-only.
- **Live mode:** **disabled**. The real CLI's isolation is only **partially verified**: OS-level egress blocking and TLS were not tested.
- **Status:** REFEREE is **not production-ready**.

## Known limitations and unverified items
- **Real Flagsmith data:** a read-only snapshot of a real experiment was captured with the Flagsmith CLI and audited successfully (see `docs/security/real-account-and-cli-verification.md`). The demo and benchmark data remain synthetic, and no real application repository was audited.
- **Direct live mode is disabled.** The real CLI's isolation is partially verified: credentials are host-scoped and are not forwarded on redirects (loopback tests). OS-level egress blocking and TLS were not verified.
- **Platforms and versions:** only Windows 10 + Python 3.14 has run the suite. Linux, macOS and Python 3.10–3.13 are unverified.
- **Real repositories:** none has been audited. The scanner is heuristic, not a JS/JSX parser, and React/JSX files are largely UNKNOWN.
- **Human time:** no human time-saving has been measured.
- **RF003 is conservative.** Event names in constants, variables or wrapper functions are not resolved; calls in JSX or ambiguous code are not confirmed; reassigned, shadowed or parameter receivers are not established. All of these are UNKNOWN, never a FAIL or a patch. Bracket-notation calls (`flagsmith['trackEvent'](...)`) are not seen.
- **Not production-ready.**

## Submission checklist
- [x] `LICENSE` added: MIT, `Copyright (c) 2026 Ubedullah Allah Dino`.
- [ ] Git repository initialised, committed and pushed to GitHub. **Needs your approval;** see `docs/release/release-checklist.md`.
- [x] First CI run reviewed: run #1 passed on commit `26a6990`.
- [ ] Demo video recorded (2–3 min, following `demo-video-script.md`) and uploaded. **Needs you.**
- [ ] Optional: a human timing trial run with `benchmark/README.md`; record the results there.
- [ ] Optional: a snapshot captured from your own Flagsmith account, rehearsed off camera.
- [ ] Submission form filled in with the description above, the repository URL and the video URL. **Needs you.**
