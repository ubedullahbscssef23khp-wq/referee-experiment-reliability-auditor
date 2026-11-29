# Auditing against Flagsmith: snapshot mode

`referee experiment <repo> --snapshot <dir>` audits a repository against an experiment's real configuration in Flagsmith:
- the experiment, its feature flag and variations;
- the metric and the event name it counts;
- the warehouse status.

You capture that configuration with the **official Flagsmith CLI**, and REFEREE reads the files.

## Why snapshots
REFEREE can also start the Flagsmith CLI itself, but that mode is **disabled**. The CLI decides where to send your credentials (flag, environment, user settings, redirects), and that behaviour has not been verified. With a snapshot:
- **You run the read-only `GET` requests yourself,** with your own CLI login. The environment key stays in your shell.
- **REFEREE starts no process and opens no network connection.** It only reads files.
- **The data goes through the same strict validation as a live response:** documented fields only, no type coercion, cross-checked IDs and project, and a size limit.
- **Every finding is labelled `snapshot`, never `live`.** The report states when the data was captured.

## Capture
You need the Flagsmith CLI, logged in to your account. Keep the snapshot **outside** the audited repository (REFEREE refuses one inside it). Do not commit it: the feature response can list owners, and the warehouse response can contain connection settings.

```bash
export FLAGSMITH_ENVIRONMENT=...          # your environment key: set it in your shell, never paste it anywhere else
mkdir ../flagsmith-snapshot
referee experiment . --snapshot ../flagsmith-snapshot --experiment-id <experiment-id> --project <project-id>
```
On the first run there is no `experiment.json` yet, so REFEREE prints the exact command to capture it. The command uses the full path of your snapshot folder:
```
flagsmith api "api/v1/environments/$FLAGSMITH_ENVIRONMENT/experiments/<experiment-id>/" -X GET --api-url https://api.flagsmith.com --no-input > "<full path>/flagsmith-snapshot/experiment.json"
```
In PowerShell, write the variable as `$env:FLAGSMITH_ENVIRONMENT`, and set it with `$env:FLAGSMITH_ENVIRONMENT = "..."`.
Run it, then run `referee experiment` again. REFEREE reads the feature and metric IDs from `experiment.json` and prints the remaining commands:
- `feature.json`;
- one `metric-<id>.json` per metric;
- optionally `warehouse-connections.json`.

Windows PowerShell's `>` writes UTF-16. REFEREE accepts UTF-8 and UTF-16 files with a byte-order mark.

Optionally, add a `snapshot.json` so you don't need to repeat the IDs:
```json
{"format": "referee-flagsmith-snapshot/1", "project": 1001, "experiment": 2001,
 "environment_name": "Development", "captured_at": "2026-11-29T10:00:00Z"}
```

## Files
| File | CLI request (GET) | Required |
|---|---|---|
| `experiment.json` | `api/v1/environments/<env>/experiments/<id>/` | yes |
| `feature.json` | `api/v1/projects/<project>/features/<feature id>/` | yes |
| `metric-<id>.json` | `api/v1/environments/<env>/experiment-metrics/<id>/` | yes, one per metric |
| `warehouse-connections.json` | `api/v1/environments/<env>/warehouse-connections/` | no. Without it, LF110 is UNKNOWN |
| `snapshot.json` | written by you | no |

These file names are the only paths REFEREE reads, and the metric ID must be an integer.

**Refused:**
- links, junctions and hard-linked files;
- files over 2 MB;
- invalid JSON;
- a captured API error body such as `{"detail": "Not found."}`.

If a required file is missing or unusable, there is **no verdict**: missing Flagsmith data never becomes a PASS.

## What is and is not verified
- **Verified offline by the test suite** (`tests/test_snapshot_workflow.py`): the validation, the fail-closed behaviour, and that no process or socket is used.
- **Verified with a real account (2026-11-29):**
  - A snapshot of a real running experiment was captured read-only with Flagsmith CLI v2.0.0, using the CLI's keychain login.
  - It passed REFEREE's strict validation, and the audit was reproducible and cross-checked against the raw files. See [security/real-account-and-cli-verification.md](security/real-account-and-cli-verification.md).
  - The demo snapshot in `demo/flagsmith-snapshot` remains **synthetic**.
- **Basis for the capture commands:**
  - The endpoint paths and response fields come from Flagsmith's official OpenAPI schema (`api.flagsmith.com/api/v1/swagger.json`), as cited in `src/referee/live.py`.
  - The command form `flagsmith api <path> -X GET --api-url … --no-input` matches `flagsmith api --help` for CLI v2.0.0, and was used for the real capture. The body is on standard output; errors are on standard error with a non-zero exit.
- **Credentials:**
  - The CLI uses its own login (keychain), `FLAGSMITH_API_KEY` (a `{prefix}.{secret}` Admin key) or `FLAGSMITH_ACCESS_TOKEN`.
  - These are scoped to `api.flagsmith.com`, and the CLI refuses to use them for any other host.
  - The environment's client-side key is **not** an Admin credential; it appears only in the request path.
- **REFEREE does not re-read the snapshot from Flagsmith.** The output shows the capture time and its age in days. If the experiment changed after capture, capture again.
