# Release checklist

This checklist is for preparing the repository for publication, or for a later release. Each step that changes something outside the working tree needs the maintainer's explicit approval.

## Before the first commit
- [x] `LICENSE` exists with the standard MIT text and the confirmed copyright holder and year (2026, Ubedullah Allah Dino).
- [ ] The full suite passes: `python -m pytest -q -p no:cacheprovider`. Record the collected, passed, failed and skipped counts.
- [ ] Only files from the reviewed staging list are staged, by name. Do not use `git add -A`.
- [ ] `git check-ignore -v` reports every local-only path as ignored: `.venv/`, `flagsmith.json`, `_restore/`, `.referee/`, `.vscode/`, `__pycache__/` and `*.egg-info/`.
- [ ] The staged files contain no credentials, environment keys, local paths or real Flagsmith project, environment, feature, experiment or metric IDs.
- [ ] The commit author name and email are the identity the maintainer wants to show publicly.

## First publication
Status verified on 2026-11-29:
- [x] Created the GitHub repository as **private** and pushed `main` (first commit `26a6990`).
- [ ] Enable **private vulnerability reporting** (Settings → Code security). `SECURITY.md` points reporters to it. **Not enabled yet:** the GitHub API reports `"enabled": false`.
- [x] Let `.github/workflows/tests.yml` run, and record the result in the README's verification table. Runs #1 (`26a6990`) and #2 (`4ec6d4c`) passed. No status badge has been added.
- [x] Reviewed the repository, then made it public. Anonymous access returns HTTP 200, and the API reports `visibility: public`.

## Keep true over time
- [ ] The README status, the verification table and `SECURITY.md` match the latest evidence.
- [ ] Each action in `.github/workflows/` is pinned to a full commit SHA, with the version tag in a comment.
- [ ] `.github/ci-constraints.txt` is updated deliberately. It pins the dependency versions the suite was last verified with.
- [ ] Live Flagsmith access stays disabled until the real CLI's destination and credential-forwarding behaviour has been verified, and that verification is documented.
