# REFEREE behaviour reference

Detailed behaviour of the scanner, rules, safety model, verdict, CLI adapter and the (disabled) live audit.
This text was the reference half of the README up to Phase 1.6; it moved here unchanged in Phase 1.7 apart from two
headings (internal phase labels removed) and synthetic placeholders for development identifiers. Phase numbers in the
text mark when a behaviour was introduced; the matching reports are listed in the [documentation index](../README.md).

## Scan scope
- **Never scanned (any depth):** `.git` `.hg` `.svn` `node_modules` `.venv` `venv` `__pycache__` `.pytest_cache` `.mypy_cache` `.ruff_cache` `.tox` `dist` `build` `.referee` `_restore`. Only exact directory names match: `_restored/` or `my_venv/` are scanned.
- **`--exclude PATH`** (repeatable, on `scan`, `fix`, `verdict`): a path **relative to the scan root**, using `/` or `\`. It skips that file or directory and everything below it, matching whole path components only (`--exclude src/gen` skips `src/gen/x.js`, not `src/generated/x.js` or `lib/src/gen/`). It also covers the direct `node_modules/<sdk>/package.json` version lookup. Absolute paths, `..`, and values that would exclude the whole root are rejected with exit code 2. Exclusions are printed by `scan` and `verdict`, and recorded in `excluded` in `--json` output. Because excluded code was not audited, a verdict that uses them is reported as `human-accepted`, never `verified`.
- **Case:** on Windows, default and explicit exclusions match case-insensitively (`Node_Modules`, `--exclude SRC/GEN`). On other platforms matching is case-sensitive; this behaviour is only tested on Windows.
- **Redirections are never followed:** file and directory symlinks, Windows directory junctions and other name-surrogate reparse points are skipped. Every file is also checked to resolve inside the scan root before it is read. A redirect named like a default-skipped directory (a `node_modules` junction, for example) is skipped silently, exactly like the real directory. A leading UTF-8 BOM is accepted.
- **Nothing unread is hidden:** any path that could hold evidence but was not read becomes an **RF000 "Path not read"** UNKNOWN finding (also listed in `skipped` in `--json` output). This covers a redirected directory, a redirected or hard-linked source/manifest file, a non-UTF-8, oversized, unreadable or invalid-JSON source/manifest, and an unreadable directory. Like every UNKNOWN, it blocks SHIP-ELIGIBLE until it is fixed, excluded or accepted.
- Repository-relative paths in output, fingerprints and diffs always use `/`, on every platform. `--accept` also accepts fingerprints copied from older Windows output (`src\a.js`).

## Exit codes
| Code | Meaning |
|---|---|
| 0 | Success: `scan` found no FAIL; `verdict` is SHIP-ELIGIBLE or KEEP RUNNING; `fix`/`undo` completed; `adapter-check` passed (only reachable with an injected, mocked runner: see `experiment`) |
| 1 | Negative audit outcome: `scan` found a FAIL, `verdict` is **INVALID**, or `adapter-check` failed (CLI missing or refused, auth failed, results request failed). `experiment` (with `--snapshot`, or with recorded responses injected in tests) exits 1 when its verdict is **INVALID** or the Flagsmith configuration could not be read. After an approved `--apply`, the patched files are rescanned and the exit code describes the **rescanned** code. Before the competition sprint it described the pre-patch audit. |
| 2 | Usage, configuration or approval error: bad arguments or `--exclude`, a scan path that is not a directory, `--apply` without a terminal or with no answer on stdin, a refused patch, a refused undo, a filesystem error during `fix --apply`/`undo` (reported, never a traceback); and **live mode disabled**: `experiment` against the real CLI, and `adapter-check` after its unauthenticated `--version` check (nothing is sent) |

`verdict` used to always exit 0, and `adapter-check` exited 0 even when its checks failed.

## Rules
| ID | Checks | Auto-fix |
|----|--------|----------|
| RF001 | SDK version: node_modules, then `package-lock.json` / `yarn.lock` / `pnpm-lock.yaml`, then declared range (a range alone is only a low WARNING, never PASS) | no |
| RF002 | `flagsmith feature variant add` without `--key` (also `--variants`) | yes (adds `--key`) |
| RF003 | Flagsmith `trackEvent` name vs metric event (case-sensitive), reserved `$` names; unresolved names, receivers and ambiguous code are UNKNOWN (details below) | yes (case mismatch, unambiguous literal only) |
| RF004 | `identify` before experiment flag (same file, textual order); Node identity argument. Identity set in another file is UNKNOWN, never PASS | no |
| RF005 | Generated identities (`Math.random`, `randomUUID`, `uuid`, `nanoid`, `Date.now`, `faker`, ... incl. via a local variable) | no |
| RF006 | Script exits without `flushEvents()` (client) / `close()` (Node) | only when insertion is provably safe |

Every result is **PASS / FAIL / WARNING / UNKNOWN**. Findings that rest on textual analysis are tagged `[heuristic]`. REFEREE never reports PASS when it can't establish something.

**RF006 auto-fix** inserts `await ...` only if the `process.exit()` line is a standalone statement inside an async function, or at top level of an ES module (`.mjs`, or `.js` with `"type": "module"`). CommonJS top level, sync functions, brace-less `if`, and `.then(() => process.exit())` are **recommendation-only**.

**RF003 call and name handling** (RF003 correctness review and Phase 2.2 reliability fixes, 2026-11-29):
- **Which calls count.** A `trackEvent` call counts as a Flagsmith conversion only if its receiver is established as the Flagsmith SDK in the same file:
  - a default, namespace, named or `require` import from a Flagsmith package (`flagsmith`, `flagsmith/*`, `@flagsmith/*`, `flagsmith-*`, `react-native-flagsmith`);
  - `new X(...)` of such an import, `useFlagsmith()` or `createFlagsmithInstance()`, or a plain alias of one of these;
  - the conventional global `flagsmith` (or `window.flagsmith`, `globalThis.flagsmith`), when the file does not bind that name to anything else.
- **Every binding site is checked.** REFEREE collects all bindings of a receiver name in the file: imports, declarations, function, arrow and method parameters, and plain reassignments.
  - A name whose bindings disagree is **not established**. Examples: `let fs = flagsmith; fs = mixpanel`, a shadowing `const flagsmith = mixpanel` inside a function, a parameter named `flagsmith`.
  - REFEREE does no scope or data-flow analysis, so this is per file, not per scope. A name bound twice to the SDK (for example `const fs = useFlagsmith()` in two components) stays established.
- **Other libraries are ignored.** A receiver whose every binding is another third-party package (for example `mixpanel-browser`) is not Flagsmith, and gets no finding and no patch.
- **Unestablished receivers are UNKNOWN, never FAIL and never patched.** This covers a local wrapper module, `this.client`, an unbound name, a bare `trackEvent(...)`, a parameter, and a reassigned or shadowed name. They are reported ("Event receiver not established") only when their event could be the metric's.
- **Recognised call forms:**
  - `x.trackEvent(...)`, `x?.trackEvent(...)` and `x.trackEvent?.(...)`;
  - a bare `trackEvent(...)` in expression context, including after `return`, `await`, `yield`, `typeof`, `void`, `case`, `else`, `do`, `in`, `of`, `delete`, `throw`, and at the start of a statement;
  - TypeScript type arguments up to two levels deep and 128 characters, which may span lines (`trackEvent<Record<string, number>>(...)`).

  Comments between the receiver and `.trackEvent` are skipped. `function trackEvent(`, `function* trackEvent(` and method definitions `trackEvent(...) {` are declarations, not calls.
- **Unparsed usages make missing events UNKNOWN.** Any other in-code use of `trackEvent` gives "trackEvent usage not parsed" UNKNOWN (once per file), and every unmatched metric event becomes "Metric event not established" instead of "never tracked" FAIL. Such uses include a reference (`const t = flagsmith.trackEvent`), a `typeof` check, an import, a property key, and type arguments deeper or longer than supported. A separately confirmed mismatch is still a FAIL. Up to 1,000 such usages are counted per file.
- **Only single string literals are compared.** Variables, constants, function parameters, `${...}` templates and concatenation are **not resolved**: they give "Dynamic event name" UNKNOWN. Escapes other than `\'`, `\"`, `` \` `` and `\\` are not interpreted (UNKNOWN). The same literal parser is used by LF001: a concatenated or escaped flag name is UNKNOWN, not a mismatch.
- **Per-metric uncertainty.** A metric event that no confirmed call sends gives "Metric event never tracked" FAIL only when no unresolved or unparsed call could send it. Otherwise it gives "Metric event not established" UNKNOWN. "Never tracked" describes the scanned repository only: events sent by other services are not visible.
- **Ambiguous code.** Calls in lexically ambiguous code (from the line where lexing loses sync, or anywhere in a file with a JSX closing tag) give "Event call in ambiguous code" UNKNOWN, with no automatic fix. In React/JSX files a genuine mismatch is therefore reported UNKNOWN, not FAIL.
- **Patch safety.**
  - The automatic fix is offered only when the literal occurs exactly once, quoted, on its line, and has no escapes.
  - Uniqueness is counted once per (file, line, literal), so a minified line is scanned once per distinct literal, not once per call.
- **Remaining limits:**
  - receiver identity across files, `export`/`import` of wrapper modules, and control flow are not analysed;
  - a call written with bracket notation (`flagsmith['trackEvent'](...)`) is not seen at all, because the name is inside a string. If it is the only call sending a metric's event and another Flagsmith call exists, that metric can still be reported "never tracked" (FAIL);
  - the per-occurrence receiver lookback is bounded to 256 characters.

## Safety model
- Dry-run by default; `--apply` needs a TTY and a typed `y` per patch.
- All targets are validated before any write: relative path, no `..`, no symlinks on the path (files, directories, `.referee`), regular file, unchanged since the scan.
- Originals are backed up under `.referee/backups/`; writes are atomic; if any write fails everything already written is rolled back. `referee undo` restores exact bytes (CRLF preserved).
- **Backup folder boundary.** `.referee`, `.referee/backups` and everything REFEREE creates below them must be real directories inside the repository. A symlink, a Windows junction or another redirecting reparse point is refused before anything is written, and so is a `.referee` that is a file. The error names the offending path. REFEREE never writes elsewhere instead.
  - New backup folders and files use exclusive creation, so a pre-planted entry is never followed.
  - Each directory is re-validated right after it is created, and a partial backup is removed when backup creation fails.
  - `undo` and rollback read backups only from that validated tree. Hard-linked backup files and malformed manifests are refused with exit 2, so content from outside the repository can never be restored into it.
  - If a rollback is refused because the backup folder was tampered with mid-operation, the error lists the files left patched.
  - **Failure reporting.** `fix --apply` and `undo` never end in a traceback; they exit 2 with an explanation.
    - If a write or a rollback restore fails, the error lists exactly which files were restored and which were left patched. The backup is kept, so `referee undo` can finish the job once the cause (for example, a read-only file) is fixed.
    - A failed `undo` reports what was restored and what was not, keeps the backup, and can be re-run.
    - Temporary files are removed on failure, including temp files that inherited a read-only attribute. Only a regular, non-redirected file is ever removed, and a cleanup failure is reported.
    - Error messages show repository-relative names, never absolute paths.
    - If stdin ends before an answer (for example, redirected from `NUL`), `fix --apply` applies nothing and exits 2.
  - **Concurrent modification.** Threat: another process that can write inside the repository while REFEREE runs. Python's file APIs are path-based, so a directory could be swapped between REFEREE's last check and an open or `os.replace`.
    - Windows (Phase 1.4.3): every directory from the repository root down to the one being written is **pinned** for the whole open/write/replace -- opened without delete sharing, so it cannot be deleted, renamed or replaced by a junction meanwhile -- and verified to be a real directory inside the repository. This covers backup files, the manifest, patched targets, rollback and undo.
    - This closes two Phase 1.3 residuals, both reproduced before the fix: the open could create an **empty** file at a redirected location; and, worse than previously documented, a directory moved away after verification made `os.replace` deliver the **patched content outside the repository while `fix --apply` reported success**.
    - Second layer, everywhere: every file REFEREE creates is verified immediately after the open and **before any byte is written** (same file at the expected path, not hard-linked, inside the repository, no redirected parent in the backup tree). On POSIX and macOS this is the only layer (directory pinning is Windows-only and not implemented there), so the residuals above still apply on those platforms, which are not verified anyway.
    - Concurrent edits (Phase 1.5): the bytes backed up are the bytes verified against the approved fingerprint, and each target is re-checked (directories pinned) immediately before it is replaced; a file edited during apply is refused and everything is rolled back, instead of the edit being overwritten or lost. On Windows (Phase 1.6) the target is held open with writers denied from that check through a POSIX-semantics rename, so an in-place writer gets an error instead of losing its edit, and a file already open for writing in another program is refused. Residuals: another program deleting or renaming the target in that instant (Windows); on POSIX, and on volumes without POSIX-semantics rename (e.g. FAT), an edit landing between the check and `os.replace`. Rollback leaves a file that was edited after REFEREE patched it as edited, names it, and keeps the backup for `referee undo --force`.
    - Backup integrity (Phase 1.5): undo refuses a backup whose content does not match the original recorded when it was taken; `--force` does not override this (it only overrides edits made after REFEREE's change).
    - A patch target reached through a symlink or junction is refused before any backup is made.
- The scanner never follows symlinks.
- REFEREE has **no code path that changes Flagsmith configuration**, ends experiments, or rolls out winners.
- Secrets are redacted from everything the adapter shows: the whole value is removed, while the label stays readable (`Authorization: Api-Key [REDACTED]`). Raw CLI output is used only for parsing and is never printed. Coverage:
  - Credential headers (`Authorization`, `Proxy-Authorization`, `X-Api-Key`, `Api-Key`, `X-Auth-Token`, `Cookie`, `Set-Cookie`) are redacted **to the end of the line**, whatever the value looks like.
  - `name=value`, `name: value`, `name => value`, `name -> value`, URL-encoded `name%3Dvalue`, `<name>value</name>`, and `name value` (space-separated, token-like values only), where a `_`/`-`/camelCase component of the name is a credential word (`token`, `api_key`, `FLAGSMITH_API_KEY`, `bearer_token`, `accessToken`, `secretKey`, `csrftoken`, `sessionid`, ...). Quoted and escaped JSON/YAML strings, URL query parameters and nested dict keys are covered. Names that only describe a credential (`token_count`, `token_type`, `password_policy`, `token_endpoint`, ...) are left alone.
  - **Weak names** (`pass`, `auth`, `key` as a component, e.g. `db_pass`, `clientAuth`, `?key=`) are redacted only when the value looks like a token (16+ characters, letters mixed with digits, or symbols). So `key=buy_now` (a Flagsmith variation key) and `auth=disabled` stay readable, while `key=Zq9Xw8…` and `pass=Hunter2x9z` are removed.
  - `Bearer`/`Api-Key`/`Token`/`Basic` followed by a token, Flagsmith `ser.` server keys, key-shaped segments in `.../environments/<key>/` paths, and any environment key REFEREE was given.
  - A value is left readable only if it starts with a prose word (`not`, `none`, `invalid`, `expired`, `missing`, `configured`, `ok`, ...) followed by a delimiter, and nothing token-like follows within the next 200 characters of the line. So `Secret: not configured` stays readable, while `password: Invalid!x9` and `token: expired abc123` are redacted to the end of the line.
  - Matching is linear in the input size, so hostile CLI output cannot stall REFEREE. The test suite covers inputs of 100–750 KB.

## Verdict
REFEREE does **not** recompute Bayesian results, SRM or winners (Flagsmith does that). It combines Flagsmith's decision with its own engineering diagnosis:
- `INVALID`: any FAIL. A FAIL can never be accepted away.
- `KEEP RUNNING`: no verified Flagsmith result, a non-winning result, or unresolved items.
- `SHIP-ELIGIBLE`: Flagsmith says *winning*, no FAILs, and **every** WARNING and UNKNOWN, at any severity, is fixed or explicitly reviewed (`--accept RULE@file:line`). Eligibility only: ending the experiment and rolling out stay manual human decisions.

**Evidence policy (changed in Phase 1.2).** Absence of evidence is never treated as evidence of correctness. Before 1.2, a low WARNING (for example, an SDK version known only from a declared range) and an info UNKNOWN (for example, variation keys that live in Flagsmith and are not visible in the repo) did not block SHIP-ELIGIBLE. Now they do. A repo without a lockfile or `variant add --key` evidence therefore needs those items fixed or explicitly accepted. `verdict` prints an **Evidence basis**:
- `verified`: every check PASSed.
- `human-accepted`: some unverified items were accepted with `--accept`. They are listed as accepted, not as verified.
- `incomplete`: unresolved items remain.
- `defective`: there is a FAIL.

Until the results JSON schema is verified, pass Flagsmith's dashboard decision via `--flagsmith-decision` (recorded as `user-supplied`).

## Flagsmith CLI adapter (unverified parts)
`referee adapter-check` validates the CLI, then auth (auth is skipped if the CLI is unavailable), and reports what kind of failure occurred: `not_found`, `timeout`, `os_error`, `unsafe_argument`, `auth` or `error`.

**Windows:** the CLI is located with `shutil.which`, so the `flagsmith.cmd` shim that `npm install -g @flagsmith/cli` creates is found and run by its full path, with an argument list and never `shell=True`. cmd.exe re-parses the command line of a `.cmd`/`.bat` launcher, so two limits apply, and anything else is refused before the process starts:
- Each argument must consist only of `A-Z a-z 0-9 _ . , / : = @ + -`.
- The launcher's own path must not contain `& | < > ^ % ! "` or control characters. Spaces and parentheses, as in `Program Files (x86)`, are allowed. CLI output is decoded as UTF-8, and invalid bytes become U+FFFD. `--environment` must look like a key (`[A-Za-z0-9_.-]`) and `--experiment` must be numeric.
 `get_results` uses only the documented endpoint
`GET api/v1/environments/<env>/experiments/<id>/results/` via `flagsmith api`, preserves raw JSON (redacted) and extracts **no** fields yet. Wire a verified mapping into `adapter.normalize_results`.

## Experiment audit from a Flagsmith snapshot (competition sprint)
```
referee experiment [path] --snapshot DIR [--experiment-id ID] [--project ID] [--json] [--accept FP] [--apply] [--report FILE.md]
```
- **Input:** the experiment's configuration, captured with the official Flagsmith CLI (see [flagsmith-snapshot.md](../flagsmith-snapshot.md)). REFEREE reads the files, then audits exactly as described for the live audit below.
- **No network:** REFEREE starts no process and opens no network connection.
- **Labelling:** findings carry the provenance `snapshot`, and the output says when the data was captured.
- **Snapshot location:** a snapshot inside the audited repository is refused.
- **Missing data:** missing or unusable files produce no verdict (exit 1). For each missing file, REFEREE prints the read-only `flagsmith api` command that captures it.
- **`--apply`:** after approval, the patched files are rescanned against the same configuration, and the before/after comparison is printed.
- **`--report`:** writes a Markdown report outside the repository and never overwrites an existing file.

## Live experiment audit (read-only; disabled)
```
referee experiment [path] --experiment-id <experiment-id> --project <project-id> [--environment KEY] [--json] [--accept FP] [--apply]
```
**Live authenticated requests are disabled.** API destination isolation is **UNVERIFIED** (below), so `experiment` against the real Flagsmith CLI exits 2 with `LIVE MODE DISABLED` and starts no process, and `adapter-check` stops after its unauthenticated `--version` check. There is **no override flag**: an operator acknowledgement would not verify the destination. The retrieval, validation and audit logic below is exercised only with recorded, sanitized responses (`tests/test_live_experiment.py`); their shape follows the configuration read live, GET-only, in Phase 1.4, but every identifier, key and timestamp in them is synthetic.

Reads the real experiment from Flagsmith, validates it, and audits the repository against it. Without `--environment` the project's environments are searched (bounded: 5 pages, 50 environments) for the one that holds the experiment; the environment key is kept in memory and never printed or stored in a report.

**Read-only by construction** (`src/referee/live.py`): only `GET` is accepted; every request is `flagsmith api <path> -X GET --no-input` (the CLI implies POST only for `-F`/`-f`/`--input`, which are never passed); only these paths, built from validated numeric/key parameters, are allowed:

| Purpose | Endpoint (official OpenAPI schema, `api.flagsmith.com/api/v1/swagger.json`) |
|---|---|
| find the environment | `GET api/v1/environments/?project=<id>` (paginated) |
| experiment | `GET api/v1/environments/<env>/experiments/<id>/` |
| feature + variations | `GET api/v1/projects/<project>/features/<feature id>/` |
| metric (event name) | `GET api/v1/environments/<env>/experiment-metrics/<metric id>/` |
| warehouse status | `GET api/v1/environments/<env>/warehouse-connections/` (`config`/`credentials` are never retained) |

No retries; 401/403/404/429/5xx, timeouts, invalid JSON (including over-deep nesting and over-long integers), responses over 2 MB and schema mismatches each get their own error category. The HTTP status is taken only from the CLI's own result line (`Error: GET <url> returned <NNN>`, the last such line, after the response body); a line reporting another method or host is an `isolation` failure. Limits per audit: 80 requests, 20 metrics, 5 environment pages / 50 environments, and a 300 s time budget checked before each request. For a native executable the worst case is about 300 s plus one 60 s request timeout. On Windows a timed-out `.cmd`/`.bat` launcher is not a hard bound: `subprocess.run` kills only the launcher and then waits, without a timeout, for pipes still held by its child processes; live mode therefore refuses launchers.

**API destination: hardening applied, isolation UNVERIFIED (Phase 1.4.2).** For every `flagsmith` CLI call: the binary is resolved only from absolute PATH directories (Windows `shutil.which` would otherwise try the current directory first, where a repository could plant `flagsmith.cmd`); after resolving links it is refused if it is directly in the current directory or (live mode) inside the audited repository, and live mode refuses `.cmd`/`.bat` launchers; the CLI runs in a fresh empty temporary directory and is refused if a `flagsmith.json` exists in it or any ancestor; `FLAGSMITH_API_URL`, `FLAGSMITH_SDK_API_URL` and `FLAGSMITH_CONFIG_PATH` are removed from its environment; live requests pass `--api-url https://api.flagsmith.com`; the audited repository's path is never given to the CLI. **Not established offline:** how the CLI resolves its API URL (flag, environment and user-level settings: its help documents per-instance sessions and a "credential source" but no precedence), whether it reads other files or environment variables, whether it follows redirects with credentials, and where a successful response came from (the CLI prints no URL on success; the host in its error line is checked, from a format observed on one real 404). Hence live authenticated requests are disabled; nothing overrides this. **Self-hosted Flagsmith instances are not supported.** Responses are validated strictly (no type coercion); a mismatched feature/metric id or an unknown experiment status rejects the response. If the experiment, feature or metrics cannot be read, **no verdict is produced** (exit 1). Phase 1.6: REFEREE enforces an explicit destination trust policy (`https`; host exactly `api.flagsmith.com`, no IP literals, trailing dot or look-alikes; port 443; no credentials in the URL) on the URL it passes and on every URL the CLI reports; an off-policy reported destination is an `isolation` failure. This covers REFEREE's own decisions only: the real CLI's destination handling is still unverified.

Checks: `LF1xx` audit the live configuration (variation keys present and unique, rollout references real variations, metric linked to the experiment and has an event name, warehouse status). `LF001` checks that `getExperimentFlag`/`useExperiment` reads the live feature name exactly; `LF002` checks shell `--key` references and `<flag>.value` comparisons against live **values** (never keys or ids). Only standalone comparisons are evaluated: a literal that is part of a larger expression (`'x'.slice()`, `'x'[0]`, `'x' + y`, `y + 'x'`, `'x' as T`) or a flag side that is (`typeof flag.value`, `x + flag.value`) is UNKNOWN, never PASS. At most 64 flag variables and 200 comparisons per file are analysed; exceeding either adds an explicit UNKNOWN. LF002's own scanning reads fixed windows per occurrence; that bound is LF002's alone. The live metric event feeds `RF003` (exact, case-sensitive). Identity and flushing use RF004–RF006 unchanged. Every finding is labelled `live`, `static-vs-live`, `static`, `heuristic` or `unknown`.

Verdict: the existing engine is used unchanged. The results endpoint's documented schema has no statistics or decision fields, so no decision is extracted: a live audit gives INVALID or KEEP RUNNING, never SHIP-ELIGIBLE. Fixable findings are shown as patches; `--apply` uses the same per-patch human approval as `referee fix`. `fixtures/live_experiment` is a **synthetic** demo repository (event-name case defect) for the recorded experiment.

## Known limitations
- Live mode is disabled (see above). The hardening that stays in place as defence in depth covers the CLI binary, its working directory and three environment variables only; user-level CLI settings (its login store, home-directory files) and proxy variables (`HTTPS_PROXY`) are left as they are. If live mode is ever re-enabled: the response-size limit applies after the CLI output is captured; per-request time is bounded by the 60 s timeout for native executables only; a warehouse not reported `connected` stays UNKNOWN; npm `.cmd` installs are refused by the live runner (`adapter-check --version` still accepts them).
- Scanner cost: line numbers come from a per-file newline index; RF005's declaration lookup uses a per-file index; argument parsing shares a budget of file length + 64 KiB per pass, and a file that exceeds it gets an RF000 "Analysis incomplete" UNKNOWN instead of a partial audit presented as complete. These remove the measured quadratic cases; no global linear-time guarantee is claimed for the scanner (regression tests cover files up to the 1 MB read limit).
- Synthetic fixtures (`fixtures/`, including `live_experiment`) qualify no real application: no real repository has been audited. The offline demo (`scan`, `verdict`, `fix` on fixtures, and the recorded-response tests) is the qualified scope. Not production-ready.
- Test-suite status (historical, Phase 1.6; current results are in the README): 792 collected, 780 passed, 0 failed, 12 skipped with the system Python 3.14.3 / pytest 9.0.2 (11 symlink tests need Developer Mode or admin rights; 1 test is POSIX-only). Not run: Python 3.10-3.13 (3.13 is only syntax-checked) and any POSIX/macOS platform. Every test runs under a loopback-only network guard (`tests/conftest.py`).
- Scanning is textual/heuristic (no AST, no control-flow or cross-file data-flow analysis); read the evidence line. Evidence is an excerpt of at most 240 characters (longer lines, e.g. minified code, are cut and marked); the file and line number are exact. Line numbers count `\n` only (Phase 1.5: form feeds, U+2028, U+0085 and similar no longer shift them); a file with lone carriage returns (`\r` without `\n`) gets no automatic patch, its findings are still reported. At most 200 findings per rule, file, title and status are listed; further ones become one summary finding with the same status and the exact count (the verdict is unchanged; they are not offered as automatic fixes).
- Comments, strings, template text and regex literals in JS/TS are recognised by a bounded lexical state machine, **not a JavaScript parser**: matches inside them create no findings (calls, flushes, LF002 comparisons). Where it cannot stay in sync (a `'`/`"` string reaching a newline, an unterminated comment, template or regex literal, JSX text containing a quote, and **any JSX closing tag such as `</p>`**, whose `/` is read as a regex literal: most `.jsx`/`.tsx` files are therefore reported ambiguous) the rest of the file is AMBIGUOUS: the file gets an RF000 "Lexical analysis ambiguous" UNKNOWN and LF002 comparisons there are UNKNOWN, never PASS. Regex-vs-division after `)`, `]` or `}` is decided as division. Comparisons inside template `${...}` are UNKNOWN. Other textual checks (`@flagsmith/nodejs` for Node detection, `process.exit(` for scripts) still match comments and strings. Shell/YAML/Makefile: only full-line `#` comments are skipped; commands quoted inside strings are still matched. In an ambiguous file, a PASS from the lexing-dependent rules (RF003-RF006, LF001, LF002) at or after the line where ambiguity starts, or aggregated across files, is reported UNKNOWN; FAIL and WARNING are unchanged, except RF003: a `trackEvent` call in ambiguous code is never a FAIL or a patch (see "RF003 call and name handling"). Any JSX closing tag (Phase 1.6) adds RF000 "JSX not analysed" and makes every lexing-dependent PASS in that file UNKNOWN, because JSX text between tags is lexed as code (an HTML closing tag inside a plain string also triggers this).
- JS/TS and shell setup scripts only. Python call patterns are not scanned (UNKNOWN); only the pinned version is checked. No Python lockfile support.
- Lockfile parsing is best-effort regex for package-lock v1-v3, yarn classic/berry and pnpm; unparseable lockfiles fall back to declared-range-only (WARNING).
- Brace scanner for RF006 does not understand regex literals; ambiguous cases fall back to recommendation-only.
- Node SDK `trackEvent`/`close` signatures in the fixtures are not confirmed from docs (`await close()` for Node flushing is).
- Results schema, and any REST endpoint for ending an experiment, are unverified and not used.
- On Windows without Developer Mode or admin rights, symlinks cannot be created, so the symlink tests are skipped there (with the reason shown). Junction tests run on Windows without special rights.
- Redaction is pattern-based. A secret printed with no label, no auth scheme, no `ser.` prefix and no `environments/` path context, and not supplied to REFEREE, is not recognised. Names with the plural `tokens` (`tokens=...`) are deliberately not treated as credentials, so counters like `total_tokens=7` stay readable. Values after weak names (`pass`, `auth`, `key`) that do not look like tokens (`pass=hunter`, letters only) are not redacted, and neither are environment keys shorter than 16 characters in a path, unless they were supplied. Redaction prefers to over-redact:
  - A credential header line loses any non-secret text that follows on the same line (`x-api-key: header not provided` becomes `x-api-key: [REDACTED]`).
  - A strong name redacts any non-prose value (`password -> reset link sent` becomes `password -> [REDACTED] link sent`).
  - A prose value followed by a single short word (`token: expired K`) is treated as prose.
- **Hard links (Phase 1.3):** a relevant file with more than one hard link is not read, because its content may also live outside the repository. It becomes an RF000 UNKNOWN finding, so it blocks a verified verdict until removed, excluded or accepted. The `node_modules/<sdk>/package.json` version lookup also ignores hard-linked files (pnpm stores them that way) and falls back to the lockfile.
- **Platforms (Phase 1.3 qualification):**
  - Executed: Windows 10 with Python 3.14.3 only.
  - NOT VERIFIED:
    - Symlink-specific tests: they need Windows Developer Mode or admin rights and are skipped with the reason shown. Independent evidence: 25 junction-based tests exercise the same redirect refusals, and the symlink branch of the redirect check classifies a synthesized `S_IFLNK` result as a redirect; real symlink creation and resolution on this filesystem remain unverified.
    - POSIX and macOS.
    - Python 3.10–3.13 (`requires-python >= 3.10`). The test helpers also use `Path.is_junction`, which needs Python 3.12 or later.
