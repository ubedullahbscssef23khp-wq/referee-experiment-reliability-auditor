# REFEREE — Experiment Reliability Auditor for Flagsmith

REFEREE checks whether the code behind a Flagsmith experiment actually records the data the experiment measures:
- It reads your repository and the experiment's configuration in Flagsmith, and reports each mismatch with file-and-line evidence.
- It proposes a fix where one is safe, and applies it only after you approve it.
- After a change, it rescans and shows what was resolved.

> **Status: experimental, not production-ready.** The full test suite has been run on Windows 10 with Python 3.14 only.
> REFEREE does not compute statistics or choose a winning variation: Flagsmith remains the source of truth for results.
> Built for the WeMakeDevs × Flagsmith Toggle Wars hackathon, Track 02 (AI Agents and Feature Flags).

## The problem
Flagsmith computes experiment results from the exposures and conversion events your application sends. Flagsmith cannot see your code, so nothing warns you when those events are wrong. Common causes:
- **Wrong event name:** the code sends `Order_Completed` while the metric counts `order_completed`. Matching is case-sensitive, so no conversion is counted.
- **Wrong flag name:** the code reads `checkout_cta` while the experiment's flag is `checkout_cta_copy`.
- **Wrong variation value:** the code compares the flag with a value no variation has.
- **Identity problems:** `identify` runs after the flag is read, or the identity is random, so exposures and conversions don't join up.
- **Lost events:** a script exits before buffered events are flushed.
- **Configuration problems:** a variation without a key, a metric not attached to the experiment, or no warehouse connection.

An experiment with any of these defects can run for weeks and still produce a result that means nothing.

## Who it is for
Developers and reviewers who add or change experiment instrumentation and want evidence that it matches the experiment in Flagsmith, before anyone trusts the numbers.

## How Flagsmith is used
REFEREE audits the code **against the experiment's real Flagsmith configuration**. That configuration provides:
- the flag name;
- the variation keys and values;
- the metric's event name;
- the rollout and the warehouse status.

Without it, REFEREE can only run the generic code checks.

| Flagsmith data | What REFEREE checks with it |
|---|---|
| Experiment → feature | LF001: the code reads exactly this flag |
| Feature → variations | LF002: the code compares with real variation values; LF101–LF103: keys present and unique |
| Experiment → rollout | LF104: traffic goes only to variations that exist |
| Metric → event name | RF003: every `trackEvent` name matches, case-sensitively; LF105/LF106: metric attached and has an event |
| Warehouse connection | LF110: events can be ingested at all |

**How REFEREE gets the data: snapshot mode.**
- You capture the configuration with the **official Flagsmith CLI**, using read-only `GET` requests that you run with your own login. REFEREE prints the exact commands. See [docs/flagsmith-snapshot.md](docs/flagsmith-snapshot.md).
- REFEREE reads those files with strict schema validation. It starts no process and opens no network connection.
- Findings are labelled `snapshot`, and the report says when the data was captured.

**Direct live mode is disabled.** REFEREE also has a mode that runs the CLI itself, but it is disabled: the real CLI's destination and credential-forwarding behaviour has not been verified. The proposed verification is in [docs/security/live-cli-verification-request.md](docs/security/live-cli-verification-request.md).

## Workflow
One command covers the whole journey:
```bash
referee experiment <repo> --snapshot <flagsmith-snapshot-dir> --apply --report <outside-the-repo>/audit.md
```
1. **Validate the repository and the snapshot.** Links and junctions are not followed, and a snapshot inside the repository is refused.
2. **Read and validate the Flagsmith configuration.** If it is missing or invalid, there is **no verdict** and REFEREE prints the commands to capture it.
3. **Scan the code, correlate it with Flagsmith, and print each finding** with its evidence line and provenance (`snapshot`, `code-vs-flagsmith`, `static`, `heuristic`, `unknown`).
4. **Give a verdict:**
   - **INVALID:** there is a FAIL.
   - **KEEP RUNNING:** nothing blocking. Read the result in Flagsmith.
   - SHIP-ELIGIBLE is never given from a snapshot, because no Flagsmith decision is read.
5. **Propose a fix** where it is provably safe, as a diff.
6. **Ask for human approval** in an interactive terminal: the patch is applied only if you type `y`. Anything else, piped input and end of input all mean no change.
7. **Apply safely.** Originals are backed up and verified, and the change applies only to the exact content you approved.
8. **Rescan** the patched files against the same configuration, and print verdict and FAIL counts before → after, with the resolved, remaining and new findings.
9. **Write the report** (`--report`): a Markdown file. It never overwrites an existing file and is never placed inside the repository.
10. **Undo:** `referee undo <repo>` restores the exact original bytes, after verifying the backup.

Without Flagsmith data, `referee scan`, `fix` and `verdict` run the code checks, with the metric event typed by you (`--metric-event`).

## Installation
Python 3.10 or later according to the package metadata, but only Python 3.14 has been tested; the test suite needs 3.12 or later.
```bash
git clone https://github.com/ubedullahbscssef23khp-wq/referee-experiment-reliability-auditor.git
cd referee-experiment-reliability-auditor
python -m pip install -e ".[dev]"     # or: python -m pip install .
```
This installs the `referee` command; `python -m referee` is equivalent. The only runtime dependency is `pydantic`. No Flagsmith account is needed for the demo.

**Environment variables** (names only; REFEREE never prints their values):
- **`FLAGSMITH_ENVIRONMENT`:** your environment key. It is used **by your shell** in the capture commands REFEREE prints. REFEREE itself does not need it in snapshot mode.
- **`FLAGSMITH_PROJECT`, `FLAGSMITH_ENVIRONMENT`:** defaults for the disabled live mode only.

## Offline demo (synthetic, about one minute)
`demo/shop` is a synthetic checkout app with one realistic defect, and `demo/flagsmith-snapshot` is a **synthetic** Flagsmith snapshot (marked `"synthetic": true`). Run from the repository root:
```bash
python demo/reset_demo.py                                                        # fresh copy in demo-work/shop
referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot             # audit (dry run)
referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot --apply     # type n: nothing changes
referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot --apply --report demo-work/audit.md   # type y
referee undo demo-work/shop                                                      # original restored
python demo/verify_demo.py                                                       # the same journey, checked automatically
```
**Output** (abridged from a real run):
```text
REFEREE - EXPERIMENT AUDIT (Flagsmith configuration from a snapshot)
Flagsmith data: snapshot 'flagsmith-snapshot', captured 2026-01-01T00:00:00Z (N day(s) ago; capture again if the experiment has changed) with the Flagsmith CLI. Read from files ...
               ** SYNTHETIC DEMO DATA (snapshot.json says so): not a real Flagsmith project **
Metric       : Order completed (id 5001) event 'order_completed' [occurrence, up]

FLAGSMITH CONFIGURATION (snapshot)
[PASS   ] LF106 Snapshot metric event  <snapshot>
           why: From the Flagsmith snapshot: metric 5001 'Order completed' counts event 'order_completed' ...
REPOSITORY COMPARISON
[FAIL   ] RF003 Event name case mismatch  src/checkout.js:14  <code-vs-flagsmith>
           evidence: flagsmith.trackEvent('Order_Completed');
           why: Code sends 'Order_Completed' but the metric expects 'order_completed'. Matching is case-sensitive, so conversions are not counted.
FINAL VERDICT: INVALID   (evidence basis: defective)

HUMAN APPROVAL REQUIRED: each patch is applied only if you type y (anything else rejects it).
-  flagsmith.trackEvent('Order_Completed');
+  flagsmith.trackEvent('order_completed');
Apply patch 67f00ca484? [y/N] y
Applied: src/checkout.js

RESCAN AFTER APPLY (patched files re-read from disk)
Verdict: INVALID -> KEEP RUNNING   (evidence basis: verified)
FAIL findings: 1 -> 0
  resolved : RF003 Event name case mismatch  src/checkout.js:14  (was FAIL)
Next: no instrumentation defect remains. REFEREE never picks a winner: read the result in Flagsmith.
```

## Measured results
`python benchmark/run_benchmark.py` runs 15 deterministic synthetic cases: 13 seeded defects, one per rule family, and 2 clean controls. Measured on Windows 10 / Python 3.14.3:
- **Detection:** 13 of 13 seeded defects detected, 11 as FAIL and 2 as heuristic WARNING.
- **False alarms:** 0 unexpected FAIL or WARNING.
- **Speed:** a full audit takes about 30–60 ms per case.

**Limits of this evidence:**
- The corpus was written by this project, so this shows the rules catch the patterns they were built for. It is not real-world accuracy.
- **No human time-saving has been measured.** [benchmark/README.md](benchmark/README.md) has the 14-step manual checklist that REFEREE replaces, and a timing protocol for people to run.

## Rules
| Rule | Checks | Automatic fix |
|---|---|---|
| RF000 | Anything not read or not fully analysed (redirected/oversized/undecodable files, analysis budget, ambiguous lexing, JSX) | no (always UNKNOWN) |
| RF001 | Flagsmith SDK version, from `node_modules`, lockfiles, then the declared range | no |
| RF002 | `flagsmith feature variant add` without `--key` | yes |
| RF003 | Conversion event name vs. the metric's event (case-sensitive); reserved `$` names. Only Flagsmith SDK calls with a string-literal name are compared; constants, variables, wrappers and calls in JSX or ambiguous code are UNKNOWN | yes (letter case) |
| RF004 | `identify` before the experiment flag is read | no |
| RF005 | Unstable identities (`Math.random`, `randomUUID`, `uuid`, `Date.now`, …) | no |
| RF006 | Script exits without flushing events | only when provably safe |
| LF001–LF002, LF100–LF110 | Code vs. Flagsmith configuration, and the configuration itself (table above) | no |

Details and edge cases: [docs/architecture/reference.md](docs/architecture/reference.md).

## Architecture
```
Flagsmith CLI (run by you, GET) ──► snapshot files ──► snapshot.py (safe read, strict schema) ──► live.retrieve
repository ──► scanner.py (RF000–RF006) + live.py (LF rules) ──► findings ──► verdict.py
findings ──► patches.py (diffs) ──► approval.py (per-patch y; backups; guarded replace; undo) ──► rescan ──► report.py
```
| Module | Responsibility |
|---|---|
| `snapshot.py` | Reads Flagsmith CLI output from files: fixed names, no links, size limit, UTF-8/UTF-16, error-body detection; prints capture commands |
| `live.py` | Strict Flagsmith models and cross-checks; LF rules; correlation with the scan; the disabled live client |
| `scanner.py` | File discovery inside the repository boundary; bounded JS/TS lexical map; RF000–RF006; resource limits |
| `verdict.py` | Conservative verdict from findings, human acceptances and an optional Flagsmith decision |
| `patches.py`, `approval.py` | Reviewable diffs; interactive approval; verified backups, apply, rollback, undo |
| `report.py`, `cli.py` | Markdown report and rescan comparison; the `referee` command |
| `adapter.py` | Runner for the Flagsmith CLI (used only by the disabled live mode and `adapter-check`) |

## Security boundaries
- **Snapshot mode:** no process and no network connection. Snapshot files are read only by fixed names, with no links, junctions or hard links, and with a 2 MB limit. The data is validated strictly, without type coercion.
- **Direct live mode is disabled,** with no override. Its destination policy is tested (https, host exactly `api.flagsmith.com`, port 443, no credentials in the URL); the real CLI's behaviour is not.
- **Every file change needs a per-patch `y`** in an interactive terminal. A FAIL can never be accepted.
- **Apply/undo integrity:** patches bind to the exact approved content; concurrent edits are refused rather than overwritten; backups are verified before undo. On Windows the final replacement is guarded against concurrent writers.
- **The report** is never written inside the repository, and never overwrites a file.
- **No Flagsmith changes:** REFEREE has no code path that changes Flagsmith, ends experiments or rolls out variations.

See [SECURITY.md](SECURITY.md).

## Tests
```bash
python -m pip install -e ".[dev]"
python -m pytest -q -p no:cacheprovider
```
- **Reference result** (Windows 10, Python 3.14.3, pytest 9.0.2): 943 collected, 931 passed, 0 failed, 12 skipped.
  - 11 of the skipped tests use symlinks, which need Developer Mode or admin rights.
  - 1 skipped test is POSIX-only.
- **Offline suite:** a guard fails any non-loopback connection made by the test process, and the Flagsmith CLI is never executed. The guard does not cover child processes; the snapshot tests separately assert that no process is started.
- **CI:** `.github/workflows/tests.yml`: GitHub Actions `tests` workflow (offline suite on a Windows runner, Python 3.14) **passed** on every pushed commit so far: [run #1](https://github.com/ubedullahbscssef23khp-wq/referee-experiment-reliability-auditor/actions/runs/46259452084) on `26a6990` and [run #2](https://github.com/ubedullahbscssef23khp-wq/referee-experiment-reliability-auditor/actions/runs/46260471865) on `4ec6d4c` (latest verified, 2026-11-29). It runs the offline suite, the demo check and the benchmark.

## Verification status
| Area | Status |
|---|---|
| Snapshot audit, approval, apply, rescan, report, undo | Implemented; tested offline with the synthetic demo and the test suite (Windows 10, Python 3.14) |
| Snapshot captured from a real Flagsmith account | **Verified** (2026-11-29): a read-only capture of 5 GET requests passed strict validation, and the audit was reproducible and cross-checked ([evidence](docs/security/real-account-and-cli-verification.md)). The code side was a synthetic fixture |
| Direct live mode (REFEREE runs the CLI) | Implemented, **disabled**. Real CLI isolation is **partially verified**: host-scoped credentials, `--api-url` precedence and credential stripping on redirects were tested against loopback; OS-level egress blocking and TLS were not |
| Linux, macOS, Python 3.10–3.13 | **Unverified** |
| Real application repositories | **None audited**; synthetic fixtures are not real-application qualification |
| Human time saved | **Not measured** (protocol in `benchmark/README.md`) |
| GitHub Actions CI | **Passed** on GitHub Actions, Windows runner, Python 3.14: [run #1](https://github.com/ubedullahbscssef23khp-wq/referee-experiment-reliability-auditor/actions/runs/46259452084) (`26a6990`) and [run #2](https://github.com/ubedullahbscssef23khp-wq/referee-experiment-reliability-auditor/actions/runs/46260471865) (`4ec6d4c`); other platforms not run |

## Known limitations
- **The scanner is textual and heuristic.** It is not a JavaScript/JSX parser and does no cross-file data flow. Files with JSX closing tags have their pass results reported as UNKNOWN.
- **Supported code:** JS/TS and shell setup scripts only. Lockfile parsing is best-effort.
- **RF003 does not resolve event names held in constants or variables, or passed through wrapper functions.** These calls, and calls in JSX or ambiguous code, are reported UNKNOWN, never as a confirmed mismatch.
- **RF003 receiver identity is per file, without scope analysis.** A receiver that is reassigned, shadowed or a parameter is UNKNOWN, never a FAIL or a patch. Cross-file wrappers are not followed. A call written as `flagsmith['trackEvent'](...)` is not seen at all.
- **Snapshot freshness:** a snapshot is not re-checked against Flagsmith. Capture again after the experiment changes.
- **POSIX residual:** a sub-millisecond race window remains on POSIX and on volumes without POSIX-semantics rename.

Full list: [reference — Known limitations](docs/architecture/reference.md#known-limitations).

## Documentation
- [Documentation index](docs/README.md)
- [Flagsmith snapshot mode](docs/flagsmith-snapshot.md)
- [Behaviour reference](docs/architecture/reference.md)
- [Security policy](SECURITY.md)
- [Hackathon submission package](submission/README.md)

## License
REFEREE is released under the MIT License. The full text is in the root [LICENSE](LICENSE) file: Copyright (c) 2026 Ubedullah Allah Dino.
