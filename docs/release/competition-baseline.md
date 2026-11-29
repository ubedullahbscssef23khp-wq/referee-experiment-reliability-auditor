# Competition sprint: baseline and Track 02 gap analysis

Recorded on 2026-11-29, before any sprint change. This is a new record; earlier phase reports are unchanged.

## Baseline
| Item | Value |
|---|---|
| Command | `C:\Python314\python.exe -m pytest -q -p no:cacheprovider -rfEsx` |
| Interpreter | CPython 3.14.3 (64-bit, Windows 10), pytest 9.0.2, pydantic 2.12.5 |
| Result | 792 collected: **780 passed, 0 failed, 12 skipped, 0 xfailed**, exit 0 |
| Duration | 72.0 s (78 s wall-clock) |
| Skips | 11 × symlink creation (WinError 1314: needs Developer Mode or admin rights); 1 × POSIX-only shim test |

**Repository state:**
- not a Git repository, with no remote;
- `LICENSE` absent while `pyproject.toml` declares MIT;
- CI workflow present but never run.

**Earlier phase facts:** the Phase 1.7 facts are confirmed. Phase 1.5 and 1.6 counts are historical; the suite has grown since then.

**Criteria source:** the official WeMakeDevs pages were not fetched, because the sprint rules forbid unapproved network access. The Track 02 criteria used here are the ones quoted in the sprint brief.

## Gap analysis (before the sprint)
| Requirement | Evidence before the sprint | Status | Gap |
|---|---|---|---|
| Flagsmith is core | `live.py` validates Flagsmith experiment, feature, metric and warehouse data and correlates it with code (LF001, LF002, metric event → RF003, LF1xx). | **FAIL** in any runnable workflow | The only way to obtain Flagsmith data is `experiment`, which is hard-disabled. Offline, Flagsmith appears only as strings the user types (`--metric-event`, `--flagsmith-decision`). |
| CLI/API/MCP integration | `flagsmith` CLI runner (`adapter.py`), GET-only allow-list, destination policy | **BLOCKED** (live) | The real CLI's destination isolation is unverified. Verifying it needs approval and an isolated sandbox. |
| Real end-to-end workflow | `experiment --apply` on recorded responses (tests only) | PARTIAL | Not reachable by a user. No rescan after apply. No report file. |
| Human approval | Per-patch `y` in a TTY; tests for reject, EOF and non-TTY | PASS (tests) | none |
| Safe change application | Backups, SHA binding, rollback, undo verification, race tests | PASS (Windows) | POSIX unexecuted |
| Measurable time saved | none | **FAIL** | No benchmark exists |
| Clear audit output | Text output with statuses, evidence lines and a verdict | PARTIAL | Says "Verified live" even for recorded data. No before/after view. |
| Reproducible demo | Fixtures and README commands (`scan`, `fix`, `verdict`) | PARTIAL | No Flagsmith-driven demo. Approve, rescan and undo are not scripted. |
| README and setup | Phase 1.7 README, verified install | PASS | Needs the new workflow |
| Public repository preparation | Phase 1.7 staging simulation | PARTIAL | `LICENSE` holder unknown; no Git repository; publication not approved |
| Demo video preparation | none | **FAIL** | No script |

## Execution plan (ranked by judging impact, then security)
1. **Batch A: a Flagsmith integration that works without REFEREE making network requests.**
   - The user captures the experiment configuration with the official `flagsmith` CLI (their own read-only `GET`s).
   - REFEREE reads those files with the same strict schema validation, the same correlation rules and honest provenance ("snapshot", not "live").
   - Direct CLI execution stays disabled, with its verification written up as an approval request.
2. **Batch B: one command for the whole journey:** audit → proposed fix → approval → apply → automatic rescan with a before/after comparison → optional Markdown report.
3. **Batch C:** map the existing approval and integrity tests, then add the missing denial, repeat-apply and rescan cases.
4. **Batch F, ahead of D and E:** a dedicated synthetic demo. The benchmark and the output review both need it.
5. **Batch D:** a deterministic seeded-defect benchmark (detection and machine time), plus a documented manual protocol. No invented human-time numbers.
6. **Batch E:** a judge-facing output review.
7. **Docs:** README, submission package, demo script; final gates.
