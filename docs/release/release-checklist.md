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
- [ ] Create the GitHub repository as **private** and push `main`.
- [ ] Enable **private vulnerability reporting** (Settings → Code security). `SECURITY.md` points reporters to it.
- [ ] Let `.github/workflows/tests.yml` run. Record the result in the README's verification table. Add a status badge only after a successful run.
- [ ] Review the repository on GitHub. Only then decide on public visibility.

## Keep true over time
- [ ] The README status, the verification table and `SECURITY.md` match the latest evidence.
- [ ] Each action in `.github/workflows/` is pinned to a full commit SHA, with the version tag in a comment.
- [ ] `.github/ci-constraints.txt` is updated deliberately. It pins the dependency versions the suite was last verified with.
- [ ] Live Flagsmith access stays disabled until the real CLI's destination and credential-forwarding behaviour has been verified, and that verification is documented.
