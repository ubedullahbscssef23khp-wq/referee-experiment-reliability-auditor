# Phase 1.6 — Test Evidence

> **Archived engineering record (Phase 1.6).** Moved from the repository root (`PHASE_1_6_TEST_EVIDENCE.md`) during the Phase 1.7 publication preparation. Edits for publication only: local paths normalised (`<repo>` = the project checkout, `<demo-repo>` = a separate local demo repository that is not part of this project), the synthetic live-audit fixture renamed `fixtures/live_experiment` (its old name contained a development experiment ID), and references to other reports pointed at their new locations. Findings, results and numbers are unchanged. For the current status see the [README](../../README.md) and the [documentation index](../README.md).

All commands were run from `<repo>` with an explicit interpreter. No credentials, secret values or live Flagsmith data appear here.

## Environment
| Item | Value |
|---|---|
| Test interpreter | `C:\Python314\python.exe` — Python 3.14.3, pytest 9.0.2, pydantic 2.12.5 (REFEREE imported from `src/` via pytest `pythonpath`) |
| Other interpreters | `...\Python313\python.exe` 3.13.12: no pytest/pydantic, used for syntax compilation only. Python 3.12 not installed. No WSL/Linux. `.venv` not used (the `py -0p` listing printed its path from the shell's environment; it was not invoked). |
| Full-suite command | `C:\Python314\python.exe -m pytest -q -p no:cacheprovider -rfEsx --tb=short` |

## Full-suite results
| Run | Collected | Passed | Failed | Errors | Skipped | xfailed | Deselected | Time | Exit |
|---|---|---|---|---|---|---|---|---|---|
| Baseline (Phase 1.5 code) | 691 | 681 | 0 | 0 | 10 | 0 | 0 | 73.8 s | 0 |
| **Final (Phase 1.6 code)** | **792** | **780** | **0** | **0** | **12** | **0** | **0** | **94.7 s** | **0** |
| Final, real CLI and `.venv` removed from PATH, recording decoy `flagsmith.cmd` first | 792 | 780 | 0 | 0 | 12 | 0 | 0 | 103.1 s | 0 — decoy never invoked |

Skips (final): 11 × `cannot create symlinks here: WinError 1314` (Developer Mode or admin rights required; not enabled, by policy); 1 × `test_posix_script_is_found_and_run` (POSIX only).

## Per-batch results (in order)
| Batch | Before fix | After fix |
|---|---|---|
| A | `tests/test_api_destination.py` failed to import (`check_api_destination` absent). Probe: 5 off-policy reported URLs classified `error`, explicit `:443` classified `isolation` | destination + live suites: 223 passed, 1 skipped; with loopback integration: 54 passed |
| B | 5 new tests failed: writer at final step `['written']` (edit lost) in apply and undo; open-for-writing message unclear; new hooks absent | first run: 6 existing tests failed because their fault injection hooked `os.replace` only (no longer the Windows primitive) → moved to `conftest.hook_final_replace` → 335 passed, 6 skipped |
| C | — | `tests/test_path_qualification.py`: 31 passed, 2 skipped (real symlinks) |
| D | — | 3.10 grammar check (`ast.parse(feature_version=(3,10))`): 30 files, none failing; Python 3.13.12 compile with warnings as errors: 30 files, no problems |
| E | 2 of 3 new tests failed (1000 findings listed; 56,477 findings) | scanner group: 1 failure = Phase 1.4.3 precondition `len(findings) > 20000` (now summarised) → precondition moved to the summary count → 20 passed |
| F | 4 of 6 new tests failed (RF004/RF005 PASS from JSX text) | 1 failure = Phase 1.4.3 test asserting a JSX-file PASS before the ambiguity line is kept → updated to the new policy (non-JSX branch covered separately) → 26 passed |

## Local loopback test server (Batch A)
- `http.server.ThreadingHTTPServer` bound to `127.0.0.1`, ephemeral port, daemon thread, shut down after the module.
- Routes:
  - `ok`;
  - status codes 401, 403, 404, 429 and 500, with bodies containing a synthetic key and a synthetic `Api-Key` value;
  - `badjson`;
  - `big` (2.2 MB);
  - `slow` (3 s);
  - `redirect-off-host` → `http://localhost:<port>/404`;
  - `redirect-loop`;
  - `redirect-no-location`.
- The stand-in CLI is a Python script behind a `.cmd` launcher, run by REFEREE's real `make_runner` subprocess path with the real executable checks and isolated working directory/environment. It fetches only the loopback URL.
- **Observed:**
  - `ok` → parsed JSON;
  - 401/403/404/429/500/badjson/big → auth/permission/not_found/rate_limited/server_error/invalid_json/too_large;
  - the synthetic secrets never appear in the error text;
  - with a 1 s timeout through the `.cmd` launcher, `timeout` came after 3.55–3.85 s, because the launcher's child holds the pipes (the documented Windows limitation; live mode refuses launchers);
  - the reported off-host redirect → `isolation`;
  - redirect loop and missing location → `http_error`.
- **Network guard** (`tests/conftest.py`, autouse): non-loopback `connect`/`connect_ex`/`getaddrinfo` fail the test before any packet or DNS query. It is verified by `test_the_network_guard_allows_loopback_and_blocks_everything_else`, which blocks `203.0.113.1:443` and `example.com`.

## Performance (final code, loaded machine, single file, 60 s watchdog)
| Input | 120 KB | 240 KB | 480 KB | 960 KB | Peak MB | Outcome |
|---|---|---|---|---|---|---|
| Unclosed calls | 0.60 s | 1.01 s | 1.90 s | 3.32 s | 3.9 | RF000 "Analysis incomplete", 0 PASS |
| Deeply nested parens | 1.46 s | 3.01 s | 5.81 s | 11.38 s | 9.4 | 0 PASS |
| Unterminated block comment | 1.32 s | 2.36 s | 4.81 s | 9.63 s | **26.9** (Phase 1.5: 127.1) | RF000 ambiguous, 0 PASS |
| Template literals | 0.80 s | 1.48 s | 3.25 s | 5.91 s | 15.2 | 0 PASS |
| Regex literals | 0.57 s | 1.07 s | 2.20 s | 4.44 s | 7.7 | 0 PASS |
| Fake calls in comments | 0.24 s | 0.36 s | 0.90 s | 1.62 s | 4.7 | 0 PASS |

All 12 categories gave 0 PASS, and every growth factor per doubling was 1.88–2.48 (linear). The JSX row at 960 KB exceeds the 1 MB read limit in this generator (RF000 "Path not read"), a known generator artefact; it was measured correctly at 960 KB in Phase 1.5.

**Finding floods** (`scratchpad/p16/flood.py`):

| Shape, 960 KB | Findings | Peak MB | Retained MB | JSON MB | Verdict |
|---|---|---|---|---|---|
| Unterminated comment, before | 56,477 | 127.1 | 101.3 | 32.70 | INVALID |
| Unterminated comment, after | 208 | 26.9 | 0.6 | 0.12 | INVALID |
| Wrong event per line, before | 21,823 | 55.3 | 42.0 | 10.99 | INVALID |
| Wrong event per line, after | 206 | 17.9 | 0.7 | 0.10 | INVALID |

**Offline demo** (disposable copy of synthetic `fixtures/live_experiment`, `C:\Python314` + `PYTHONPATH=src`):

| Step | Exit | Result |
|---|---|---|
| scan | 1 | RF003 FAIL at `src/checkout.js:13` |
| verdict | 1 | INVALID |
| dry run | 0 | diff shown, file unchanged |
| piped `--apply` | 2 | refused |
| approved `y` | 0 | patched |
| re-scan | 0 | no FAIL |
| undo | 0 | byte-for-byte restoration |

Unrelated files are identical and all 5 fixture trees are unchanged.

**Static checks:** all 31 source and test files compile with warnings as errors; no control characters, CRLF or tabs; no secret-like strings beyond synthetic test values. No linter or type checker is installed, so none was run.

## Not run, and why
| Not run | Reason | Command for later CI |
|---|---|---|
| Real Flagsmith CLI against a loopback endpoint | would execute the real binary, which may use stored credentials or contact external services; prohibited without explicit authorization and a network-isolated sandbox | — |
| Suite on Python 3.10–3.13 | 3.13 lacks dependencies (installing is prohibited); 3.10–3.12 not installed. The suite itself needs 3.12+ (`Path.is_junction`) | `python3.X -m venv .ci && .ci/bin/pip install -e ".[dev]" && .ci/bin/python -m pytest -q -p no:cacheprovider` |
| Linux/macOS | no such environment available | same command on the target OS |
| Real Windows symlink tests | WinError 1314; enabling Developer Mode is a system-policy change | run the suite with Developer Mode enabled or as administrator |
