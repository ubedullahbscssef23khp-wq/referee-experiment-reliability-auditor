# Real-account snapshot and Flagsmith CLI isolation verification

**Date:** 2026-11-29, about 06:00–07:00 UTC.

**Environment:**
- Flagsmith CLI `v2.0.0`: a native Go build of `github.com/Flagsmith/flagsmith-cli`.
- Python 3.14.3 on Windows 10 (build 18363).
- REFEREE 0.1.0.

**Scope:** verification only. REFEREE's product behaviour was not changed. Direct live mode **stays disabled**.

**Privacy:** account, project, environment, feature and metric identifiers, the organisation name, the environment key and personal data are deliberately not reproduced here. The captured snapshot is kept outside the repository and is not published.

## Summary
| Verification | Status | Basis |
|---|---|---|
| Real Flagsmith account: read-only snapshot and audit | **PASS** | A real snapshot was captured with 5 GET requests and passed strict validation; the audit was reproducible; the facts were cross-checked from the raw files |
| Real CLI destination and credential isolation | **PARTIAL** | All 19 loopback checks and 3 keychain checks passed on two runs. Not covered: OS-level egress blocking, redirects issued by the real API host, TLS behaviour |

## 1. Real account (read-only)
**Credential:**
- The Flagsmith CLI's own **keychain login session** for `https://api.flagsmith.com`.
- `flagsmith auth status` reported `Credential source: keychain`. Its identity lines were not displayed.
- No environment key or SDK key was used as an Admin credential.
- The client-side environment key appears only inside the request path, which is how the Admin API addresses environments.

**Pre-flight (local, no request):** `flagsmith config --api-url https://api.flagsmith.com`, run from an empty working directory, reported no config file and API `https://api.flagsmith.com` (source `cli`). No `FLAGSMITH_*` variables were set.

**Capture:**
- Every request went through REFEREE's `ReadOnlyClient`:
  - an endpoint allow-list and GET only;
  - `flagsmith api <path> -X GET --api-url https://api.flagsmith.com --no-input`;
  - an empty temporary working directory, and the routing variables removed.
- A second wrapper refused anything that was not a plain GET to the pinned host.

| # | Request (environment key shown as a placeholder) | Result |
|---|---|---|
| 1 | `GET api/v1/environments/?project=<project>` | 200 (used to find the experiment's environment; **not saved**, because it contains keys) |
| 2 | `GET api/v1/environments/<environment>/experiments/<experiment>/` | 200 → `experiment.json` |
| 3 | `GET api/v1/projects/<project>/features/<feature>/` | 200 → `feature.json` |
| 4 | `GET api/v1/environments/<environment>/experiment-metrics/<metric>/` | 200 → `metric-<id>.json` |
| 5 | `GET api/v1/environments/<environment>/warehouse-connections/` | 200 → `warehouse-connections.json`, written with `config`/`credentials` removed |

There were 5 requests, all GET, all exit 0. **No mutation request was sent.**

**Provenance:**
- The experiment was found in the project's **Development** environment, with status `running`.
- The feature, metric and project IDs cross-checked (REFEREE's strict validation and an independent plain-JSON check).
- `snapshot.json` records the capture time and `"synthetic": false`.
- The audit header showed the capture time and its age.

**Privacy check:**
- `feature.json` contains a feature owner's **email address**, as the Admin API returns it. The snapshot docs warn about this.
- That address appeared **nowhere** in REFEREE's text, JSON or error output.
- No key, `ser.` token or password field was present in any saved file.

**Audit:** the code side is the synthetic `fixtures/live_experiment` app, because the real application repository was out of scope. It mirrors the experiment and sends the conversion event with the wrong letter case.

| Finding | Status | Independent cross-check from the raw files |
|---|---|---|
| RF003 event name case mismatch (`trackEvent('Checkout_Completed')` vs the metric's event) | FAIL | Metric `definition.event` differs from the code's event in letter case only |
| LF001 the code reads the experiment's flag | PASS | The flag name in the code equals the feature name |
| LF002 the compared value is a real variation value | PASS | The compared literal equals the variation's `string_value` |
| LF103 / LF104 / LF106 keys, rollout, metric event | PASS | Variation key present; the rollout references existing variations; the metric lists the experiment |
| LF110 warehouse connection | UNKNOWN | The warehouse status is `created`, not `connected`, so ingestion is not confirmed |

- **Verdict:** INVALID (evidence basis `defective`), exit 1. Two runs gave identical findings and verdict.
- **Corrected code:** with the event-name case fixed, the verdict against the same real snapshot is **KEEP RUNNING**. LF110 stays UNKNOWN, and the verdict is never SHIP-ELIGIBLE.
- **Statistics:** the snapshot contains no results or statistics. REFEREE does not read or compute any, so a dashboard "winner probability" cannot lead it to recommend a rollout.

**Negative variants of the real snapshot** (on copies):

| Variant | Result |
|---|---|
| missing metric file, truncated JSON, captured API error body, unsupported status, id typed as string | no verdict, exit 1, with `not_found`, `invalid_json` or `schema` |
| stale capture time | audit runs; the header shows the age (2524 days) |
| UTF-16 re-encoding | accepted; same verdict |

**Not verified:**
- the real application repository;
- other experiments or projects;
- the experiment-results endpoint (not used by REFEREE).

## 2. Flagsmith CLI isolation (controlled local tests)
**Harness:** `tools/verify_cli_isolation.py`. It is opt-in and never run by the test suite.
- It runs the **real** CLI binary, and REFEREE's real runner and classifier.
- It uses **loopback** servers only, synthetic credentials, and a throwaway profile (`USERPROFILE`, `HOME`, `APPDATA`, `LOCALAPPDATA`, `TEMP`).
- No request was aimed at Flagsmith.
- It gave the same result on two consecutive runs: 19 of 19 PASS.

**Precedence observed with `flagsmith config`** (local): `--api-url` flag > `FLAGSMITH_API_URL` > `flagsmith.json` `apiUrl` (working directory only, or `FLAGSMITH_CONFIG_PATH`) > default.

| Check | Expected safe behaviour | Observed |
|---|---|---|
| T0 credential host-scoping | Generic `FLAGSMITH_API_KEY` / `FLAGSMITH_ACCESS_TOKEN` are not used for another host | Refused with "Credentials are host-scoped away from api.flagsmith.com"; **0 requests** |
| T1 flag vs env vs `flagsmith.json` | Only the `--api-url` host is contacted | Only A |
| T2, T3 env-only / config-only (documented risk) | These redirect the CLI when no flag is given | Both redirected to B. This is why REFEREE removes the routing variables, always passes `--api-url`, and runs in an empty directory |
| T4, T5 credential transport | Authorization header, never in the URL | `Api-Key` and `Bearer` headers; the key was not in the URL |
| T6 redirect to another host name | The authenticated request reaches A; the credential is not sent to the other host | Redirect followed; **no Authorization at the other host** |
| T7 redirect to another port on the same host | The credential is not sent to the other port | Redirect followed; **no Authorization at the other port** |
| T8 success output | Body only on stdout, empty stderr | As expected |
| T9 404 output | Non-zero exit; status line on stderr parsed by REFEREE | `Error: GET <url> returned 404 Not Found`, parsed as (GET, url, 404) |
| T10 REFEREE runner | With `FLAGSMITH_API_URL` set in REFEREE's environment, only the pinned host is contacted | Only A; success |
| T11a–d REFEREE classification of real CLI output | `isolation` for an error reported from an off-policy URL; `invalid_json`; `too_large`; no secret in messages | As expected. The error line names the loopback URL, so REFEREE's destination policy refuses it |
| T12 timeout | Classified `timeout` within the bound; no process left | 3.0 s with a 3 s test bound; no leftover process |
| T13 network (sampled) | Only the loopback server | Only `127.0.0.1:<A>` |
| T14 child processes | None | None |
| T15 file writes | None in the profile or working directory | None |

**Keychain session (real profile, loopback only, header presence recorded, never values):**
- A changed destination gave **"not logged in"** and **0 requests**, whether the change came from the `--api-url` flag, `FLAGSMITH_API_URL` or `flagsmith.json`.
- The real credential does not follow a changed destination.

**Not verified (why the status is PARTIAL):**
- **OS-level egress control:** no firewall or packet capture was used. Connection observation is sampled `netstat`, which does not see DNS or UDP.
- **Real-host redirects:** redirects issued by `api.flagsmith.com` itself were not testable. The CLI's redirect handling was verified against loopback with environment credentials. That the keychain path uses the same HTTP client is inferred, not shown.
- **TLS:** certificate validation was not exercised, because the loopback servers use http.
- **Platforms:** behaviour on Linux and macOS is untested.

## 3. Product status after verification
- **Direct live mode remains disabled.** No product behaviour was changed in this verification.
- **The evidence now supports a reviewed decision to enable it**, subject to the remaining limits above. That decision belongs to the maintainer, and enabling it would need a code change with its own tests.
- **Snapshot mode is verified with real account data.**
