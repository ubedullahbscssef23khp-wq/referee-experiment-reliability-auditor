# REFEREE — Phase 1.6 Final Security Review

> **Archived engineering record (Phase 1.6).** Moved from the repository root (`PHASE_1_6_FINAL_SECURITY_REVIEW.md`) during the Phase 1.7 publication preparation. Edits for publication only: local paths normalised (`<repo>` = the project checkout, `<demo-repo>` = a separate local demo repository that is not part of this project), the synthetic live-audit fixture renamed `fixtures/live_experiment` (its old name contained a development experiment ID), and references to other reports pointed at their new locations. Findings, results and numbers are unchanged. For the current status see the [README](../../README.md) and the [documentation index](../README.md).

Date: 2026-11-28 · Repository: `<repo>` (not a Git repository) · Evidence: [`phase-1.6-test-evidence.md`](phase-1.6-test-evidence.md)

## Executive summary

**Status: PARTIALLY QUALIFIED.** All offline acceptance gates passed:
- complete suite: 792 collected, 780 passed, 0 failed, 0 errors, 12 skipped, exit 0;
- an identical decoy-CLI run.

Three defects were found and fixed, each reproduced before its fix and covered by regression tests. The Phase 1.5 sub-millisecond replacement race (P15-02 residual) is closed on Windows.

Qualification stays partial because three things could not be verified within the safety boundaries:
- the real Flagsmith CLI's destination handling;
- any POSIX/macOS execution;
- Python 3.10–3.13 test runs.

Live mode remains disabled. **Not production-ready.**

## Scope and exclusions
- **In scope:** `src/referee/*.py`, `tests/`, `fixtures/` (read only; copies for the demo), README and the Phase 1.5 documents.
- **Excluded, never accessed:** `.venv`, `flagsmith.json`, `_restore`, `<demo-repo>`; Flagsmith API/CLI; credentials; external network.
- **Disclosure:** `py -0p` printed the `.venv` interpreter path, taken from the shell environment, while listing installations. It was not invoked.

## Repository state at start
- Phase 1.5 checkpoint and report present; source matched the end of Phase 1.5.
- Baseline: 691 collected, 681 passed, 10 skipped, exit 0.

## Batch results

### A — API destination isolation (Critical)
**Architecture fact:** REFEREE contains no HTTP client. Every Flagsmith request is made by the external `flagsmith` CLI, run as a subprocess with `--api-url`. REFEREE's own destination decisions are therefore:
1. the URL it passes;
2. how it judges a URL the CLI reports in its result line.

**P16-A1 (Low–Medium): off-policy reported destinations were misclassified.**
- **Problem:** the status-line regex captured only `[A-Za-z0-9.-]` hosts, then compared strings exactly.
  - Reported URLs with credentials (`user:pw@evil.example`, `api.flagsmith.com@evil.example`), IPv6 literals or upper-case schemes became a generic `error`, hiding an unexpected destination. The run still failed closed.
  - An explicit `:443` was misclassified as isolation.
- **Fix:** an explicit, documented trust policy `check_api_destination`:
  - `urllib.parse`-based;
  - scheme `https`;
  - host exactly `api.flagsmith.com` after case-folding (no IP literal, loopback/private/link-local, decimal IP, trailing dot, IDN or punycode look-alike, or percent-encoding);
  - port 443 or none;
  - no credentials, whitespace, control characters or backslashes;
  - the reason never quotes the URL.
- **Where it applies:**
  - to the pinned constant before every request (a tampered constant fails closed, with no process started);
  - to every reported URL.
- **Tests:** `tests/test_api_destination.py`.

**Loopback integration** (`tests/test_loopback_integration.py`): the real subprocess runner drives a stand-in CLI against a `127.0.0.1` server. Covered:
- success;
- 401 → auth, 403 → permission, 404 → not_found, 429 → rate_limited, 5xx → server_error;
- malformed JSON;
- oversized response;
- timeout;
- secret redaction;
- reported off-host redirect → isolation;
- redirect loop and missing `Location` → `http_error`, never success.

**Suite-wide network guard** (`tests/conftest.py`): non-loopback connections and DNS lookups fail the test before any packet is sent.

**Still UNVERIFIED (blocker):** how the real CLI resolves its URL (flag vs environment vs user settings), follows redirects, and whether it forwards credentials. Successful responses also carry no destination evidence. Verifying this needs the real binary in a network-isolated sandbox with synthetic credentials, which requires explicit authorization. Live mode stays disabled with no override.

### B — Apply/undo race (High)
**P15-02 residual — fixed on Windows.**
- **Reproduction:** a writer striking at the final replacement step had its edit silently lost, in both apply and undo.
- **`_replace_checked`:**
  - the target is opened read-only **with writers denied** (`FILE_SHARE_READ|FILE_SHARE_DELETE`);
  - its fingerprint is computed from that handle;
  - its identity (volume + file id) is re-verified against the path;
  - the temp file is renamed over it with **POSIX semantics** (`SetFileInformationByHandle`/`FileRenameInfoEx`) while the handle is still held;
  - a file already open for writing elsewhere is refused with a clear message.
- **Measured on this machine first:** `os.replace` is denied while such a handle is open; the POSIX rename succeeds.
- **Fallback:** volumes without POSIX rename (error 1/50/87) re-check and use `os.replace`.
- **Applied to:** apply, rollback and undo (undo without `--force`).
- **Residuals:**
  - Windows: another program *deleting or renaming* the target between the identity check and the rename (delete must be shared for the rename);
  - POSIX and unsupported volumes: the Phase 1.5 sub-millisecond window.
- **Tests:** `tests/test_apply_integrity.py` (5 new).
- **Test infrastructure:** six existing fault-injection tests hooked only `os.replace`, which is no longer the Windows primitive. Their injection was moved to `conftest.hook_final_replace` (both primitives, shared counters). Assertions were unchanged.

**Already covered and passing:**
- concurrent edits before backup, after backup and during rollback (P15-01/02/06);
- tampered backup, including with `--force` (P15-03);
- target replaced by a directory or junction;
- interrupted apply/rollback and recovery (existing rollback-incomplete and in-progress-manifest tests).

### C — Windows link and path qualification (High)
`tests/test_path_qualification.py`: **31 passed, 2 skipped. No defects.**
- **Refused:**
  - traversal (`..`, nested, backslash);
  - absolute POSIX and Windows paths, drive-relative `C:x`, UNC (both slash styles), `\\?\`, rooted, `~`, empty;
  - `NUL`/`CON`, a missing alternate data stream;
  - junctions to outside, inside the repository, nested and broken;
  - unsafe entries in an attacker-written manifest during `undo --force`.
- **Accepted:** a case variant, which resolves to the same file.
- **Scanner:** does not follow broken or nested junctions.
- **Simulated (labelled):** redirect classification of symlink and reparse-tag stat results.
- **Real symlinks:** skipped (WinError 1314).

### D — Portability (High) — partial
- All sources and tests parse under Python 3.10 grammar and compile under Python 3.13.12.
- No Windows-only module is imported at module level.
- The only API newer than 3.10 (`is_junction`) is feature-detected.
- POSIX code paths exist but are **unexecuted**: directory pinning and guarded replacement are no-ops there, falling back to verification-before-write.
- **Not run:** Python 3.10–3.13 test runs and Linux/macOS (the CI command is in the evidence file). The test suite needs Python 3.12+.

### E — Hostile input and memory (High)
- **Defect class:** unbounded diagnostic accumulation; Phase 1.5 measured 56,477 findings, a 127.1 MB peak and 32.7 MB of JSON for 960 KB.
- **Fix:** in the finding factory, at most **200 findings per (rule, file, title, status)** are materialised. Further ones return one shared placeholder, replaced at the end by **one summary finding with the same status and the exact count**:
  - the verdict is unchanged; FAIL stays FAIL, and no summary can be PASS;
  - the summary has its own fingerprint;
  - summarised findings are not offered as automatic fixes.
- **Result at 960 KB:** 208 findings, 26.9 MB peak, 0.6 MB retained, 0.12 MB JSON, verdict unchanged. The remaining peak is linear in input size.
- **Other hostile inputs:** all 12 categories are linear with 0 PASS.

### F — JSX (Medium)
**P16-F1 (Medium) — false PASS from JSX text.**
- **Problem:** JSX text between tags is lexed as code, and the Phase 1.4.3 downgrade applied only *from* the line where lexing lost sync.
  - `identify(...)`/`getExperimentFlag(...)` written as text **before** a closing tag produced an RF004 PASS.
  - A closing tag mis-read as a regex that happened to close on the same line produced RF004/RF005 PASS **with no ambiguity reported at all**.
- **Fix:** any JSX closing tag (`</x>`, `</>`) adds RF000 "JSX not analysed" (UNKNOWN), and every lexing-dependent PASS in that file becomes UNKNOWN.
- **Unchanged:** self-closing-only JSX and non-JSX ambiguity keep the previous policy.
- **Documented false positive:** an HTML closing tag inside a plain string also triggers it (UNKNOWN, never PASS).
- **Test updated to the stricter policy:** one Phase 1.4.3 test asserted the old, now unjustified, PASS.
- **Not implemented:** JSX parsing. REFEREE is not a JavaScript/JSX parser.

## Security findings summary
| Category | Items |
|---|---|
| Verified fixed | P16-A1 destination misclassification; P15-02 residual on Windows; finding/memory flood; P16-F1 JSX false PASS |
| Verified safe (offline evidence) | REFEREE's own destination policy; path/junction handling; approval binding and piped-input refusal; live gate (0 launches); no test reaches the network or runs the CLI; redaction of synthetic secrets |
| Partially mitigated | race on POSIX and unsupported volumes; Windows delete/rename by another program in the final instant; `.cmd` launcher timeouts (live mode refuses launchers) |
| Unverified | real CLI destination isolation, redirects and credential forwarding; POSIX/macOS; Python 3.10–3.13 runs; real symlink behaviour |
| Still vulnerable (known) | none confirmed in REFEREE's code |

## Residual risks
- **Live mode:** stays disabled until destination isolation is verified.
- **JSX:** React code is largely UNKNOWN, which is safe but noisy.
- **Large hostile files:** peak memory is linear in input size (about 28× the input).
- **Real repositories:** none has been audited; fixtures are synthetic.
- **Platforms:** the guarded replacement depends on Windows 10 1709+ and NTFS; elsewhere the fallback applies.

## Production readiness
**Not production-ready.** The offline workflow is qualified on Windows / Python 3.14. Production use would need:
- verified destination isolation of the real CLI;
- POSIX and multi-version CI;
- a real-repository qualification.

## Final status: **PARTIALLY QUALIFIED**
