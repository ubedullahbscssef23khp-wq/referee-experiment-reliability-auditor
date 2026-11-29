# Security policy

## Project security status
REFEREE is **experimental and not production-ready**. The latest review, [Phase 1.6](docs/security/phase-1.6-security-review.md), classifies it as **partially qualified**:

**Qualified offline on Windows 10 with Python 3.14:**
- scanning, verdicts and human-approved `fix`/`undo`;
- the repository-boundary and link checks;
- REFEREE's own API destination policy;
- secret redaction.

**Not verified:**
- how the external `flagsmith` CLI chooses its API destination, follows redirects and forwards credentials;
- Linux and macOS;
- Python 3.10–3.13;
- real symlink behaviour;
- any real application repository.

Because the CLI's destination handling is unverified, **live Flagsmith access is disabled** and has no override.

**Snapshot mode** (`referee experiment --snapshot DIR`) is how REFEREE uses Flagsmith data instead:
- **You** capture the configuration with the Flagsmith CLI, and REFEREE reads the files.
- REFEREE starts no process and opens no network connection.
- Files are read only by fixed names, with no links, junctions or hard links, up to 2 MB, and are validated strictly.
- A snapshot inside the audited repository is refused.
- **Snapshots can contain project details** (for example, feature owners or warehouse settings). Keep them outside your repository and do not commit or share them.

Tests: `tests/test_snapshot_workflow.py`. The proposed verification of the CLI's destination handling is described in [docs/security/live-cli-verification-request.md](docs/security/live-cli-verification-request.md).

## Supported versions
No releases have been published yet. Only the latest commit on the default branch is supported.

## Verified environment
| | |
|---|---|
| Operating system | Windows 10 (NTFS) |
| Python | 3.14.3 |
| Test dependencies | pytest 9.0.2, pydantic 2.12.5 |
| Full-suite result | 943 collected, 931 passed, 0 failed, 12 skipped (2026-11-29; the Phase 1.6 review itself recorded 792 collected, 780 passed) |

## Known security limitations
- **Live mode is disabled.** The hardening that stays in place covers the CLI binary, its working directory and three environment variables. It does not cover the CLI's user-level settings or proxy variables.
- **Race windows when applying patches:**
  - On Windows, another program could delete or rename a target file in the instant before it is replaced.
  - On POSIX, and on volumes without POSIX-semantics rename, a sub-millisecond window remains in which a concurrent edit could be overwritten.
- **Secret redaction is pattern-based.** An unlabelled secret that REFEREE was not given may not be recognised.
- **The scanner is heuristic.** It is not a JavaScript/JSX parser. It reports UNKNOWN rather than PASS where it is unsure, but it can still miss defects.
- **Memory on hostile input:** peak memory for a large hostile input file is linear in its size, about 28× the input.

Details: [behaviour reference](docs/architecture/reference.md) and [Phase 1.6 security review](docs/security/phase-1.6-security-review.md).

## Reporting a vulnerability
Please report vulnerabilities **privately**:
1. Use GitHub's private vulnerability reporting: the **Security** tab of this repository, then **Report a vulnerability**.
2. If that option is not available, open a public issue that says **only** that you have a security report and would like a private channel. Do not include any details in it.

This is a hackathon project maintained on a best-effort basis. No response time is promised.

### What to include
- The REFEREE version or commit, the operating system and the Python version.
- The affected command (`scan`, `fix`, `undo`, `verdict`, `experiment` or `adapter-check`) and the component, if known.
- Steps to reproduce, using a **minimal synthetic repository** or input file.
- What happened and what you expected, for example a file written outside the repository, a FAIL reported as PASS, a secret shown in output, or an unexpected network destination.
- Whether you believe the issue is exploitable by a malicious repository, a malicious local process, or the Flagsmith CLI's output.

### Never include
- **Credentials of any kind:** Flagsmith API keys, environment keys, server keys (`ser.…`), tokens, passwords, cookies, or `flagsmith.json` / `.env` files.
- **Data from real Flagsmith resources:** real project, environment, experiment or metric identifiers, dashboard exports, or unredacted CLI output.
- **Proprietary source code.** Reduce the problem to a synthetic example instead.

This applies to private reports as well as public issues. If a credential is exposed by accident, revoke and rotate it in Flagsmith immediately. Deleting a message is not enough.
