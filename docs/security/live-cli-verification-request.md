# Approval request: verifying the real Flagsmith CLI's destination handling

**Status (2026-11-29): partly performed.** The real CLI was tested against loopback servers with synthetic credentials, a throwaway profile, and the real keychain session (loopback only). Results are in [real-account-and-cli-verification.md](real-account-and-cli-verification.md). The isolated VM with host-enforced egress blocking, the packet capture and TLS (steps 1, 3 and 5 below) were **not** done. Direct live mode stays disabled until the maintainer decides otherwise. Snapshot mode does not depend on it.

## What is unknown
REFEREE would start `flagsmith api <path> -X GET --api-url https://api.flagsmith.com --no-input`. Offline evidence cannot show:
1. **URL precedence:** does `--api-url` override `FLAGSMITH_API_URL`, a project `flagsmith.json` or user-level settings?
2. **Redirects:** does the CLI follow a 30x redirect, and does it re-send the `Authorization` header to the new host?
3. **Credentials:** which credential store it reads, and whether it sends credentials to a non-default URL.
4. **Other network activity:** does it contact any host besides the API (update checks, telemetry)?

## Proposed procedure (nothing below has been run)
1. **Isolated environment:** a disposable Windows VM or Windows Sandbox with **no outbound network**, enforced by the host (firewall or a disconnected virtual switch), not by Python. The real CLI binary is copied in. The developer's machine, credential store, other local repositories and the project's local configuration files are not involved.
2. **Synthetic identity:** a fresh user profile with a **synthetic** API key (a random string) and no real Flagsmith login.
3. **Loopback endpoints:** two local HTTPS servers with a self-signed CA trusted only inside the VM. **A** returns `302 Location: https://B/...`; **B** records the headers it receives. Both log only header **names**, plus a hash of the `Authorization` value.
4. **Runs** (each with `-X GET` only):
   - (a) `--api-url A` with no environment variables;
   - (b) `--api-url A` with `FLAGSMITH_API_URL=B`;
   - (c) a `flagsmith.json` naming B in the working directory;
   - (d) the user settings naming B.

   For each run, record which host was contacted, whether the redirect was followed, and whether the synthetic key arrived at B.
5. **Packet capture** on the VM's network interface, to confirm no other destination was attempted.
6. **Output:** a short report with the results. Live mode should be enabled (in code, with tests) only if `--api-url` always wins, redirects are not followed with credentials, and no other host is contacted.

## What approval would cover
Running the real CLI binary inside the isolated VM against loopback servers with synthetic credentials. **No** request to `api.flagsmith.com`, **no** real key, and **no** change to any Flagsmith resource.
