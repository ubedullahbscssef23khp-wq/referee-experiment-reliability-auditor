# REFEREE documentation

Start with the project [README](../README.md) for what REFEREE does, how to install it, and its current verification status.

## Using REFEREE with Flagsmith
- [flagsmith-snapshot.md](flagsmith-snapshot.md): capture an experiment's configuration with the Flagsmith CLI and audit against it.

## Architecture
- [reference.md](architecture/reference.md): the behaviour reference. It covers:
  - scan scope and exclusions;
  - exit codes and rules;
  - the safety model (approval, backups, concurrency) and the verdict policy;
  - the Flagsmith CLI adapter and the disabled live audit;
  - the full list of known limitations.

## Security
- [SECURITY.md](../SECURITY.md): the security policy and how to report a vulnerability.
- [phase-1.6-security-review.md](security/phase-1.6-security-review.md): the **latest** independent security review (status: partially qualified).
- [phase-1.6-test-evidence.md](security/phase-1.6-test-evidence.md): the commands, numbers and test evidence behind the Phase 1.6 review.
- [phase-1.5-security-review.md](security/phase-1.5-security-review.md): the previous review (defects P15-01 to P15-06).

## Development history
These records document how REFEREE reached its current state. Their findings are kept as written. Some statements are superseded by later phases; the latest security review is authoritative.
- [phase-1.6-checkpoint.md](development/phase-1.6-checkpoint.md): the Phase 1.6 batch status and remaining work.
- [phase-1.5-checkpoint.md](development/phase-1.5-checkpoint.md): the Phase 1.5 working checkpoint.
- [phase-1.4.3-final-verification.md](development/phase-1.4.3-final-verification.md): the Phase 1.4.3 diagnosis-and-repair verification.
- [phase-1.1-technical-review.md](development/phase-1.1-technical-review.md): the Phase 1.1 technical review (verdict policy, RF006 auto-fix, lockfiles, approval robustness).

The archived reports' local paths were normalised for publication, with `<repo>` standing for the project checkout. Each archived report says so at the top.

## Release
- [release-checklist.md](release/release-checklist.md): the pre-publication checks and the steps that need the maintainer's approval.
- [competition-baseline.md](release/competition-baseline.md): the baseline and Track 02 gap analysis recorded before the competition sprint.
- [competition-sprint-report.md](release/competition-sprint-report.md): the sprint outcome, the scorecard and the evidence.
- [live-cli-verification-request.md](security/live-cli-verification-request.md): the original verification plan for the real CLI's destination handling.
- [real-account-and-cli-verification.md](security/real-account-and-cli-verification.md): the real-account snapshot audit and the CLI isolation results (2026-11-29).
- [../submission/README.md](../submission/README.md): the hackathon submission package.
- [../benchmark/README.md](../benchmark/README.md): the seeded-defect benchmark and the manual timing protocol.
