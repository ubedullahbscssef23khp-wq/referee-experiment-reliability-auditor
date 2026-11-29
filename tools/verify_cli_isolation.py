"""Opt-in verification of the REAL Flagsmith CLI's destination and credential behaviour (not part of the test suite).

    python tools/verify_cli_isolation.py [--cli PATH] [--json OUT.json]

Safety:
- Every URL is a loopback server started by this script. No request is aimed at a non-loopback host.
- Credentials are synthetic. The CLI runs with a throwaway profile (USERPROFILE/HOME/APPDATA/LOCALAPPDATA/TEMP), so
  it cannot load a saved login or keyring session for the real user profile... see LIMITS below.
- Servers record header NAMES and a short SHA-256 of the Authorization value; nothing secret is printed or stored.

What it shows: what the installed CLI actually does with --api-url, FLAGSMITH_API_URL, flagsmith.json, redirects
and credentials, and how REFEREE's own runner and classifier handle the real CLI's output.

LIMITS (printed at the end): connection observation is best-effort sampling of the CLI process's TCP connections
(netstat); it does not see DNS lookups or UDP, and it is not a firewall. A keyring login session cannot be tested
without a real login; the synthetic FLAGSMITH_API_KEY / FLAGSMITH_ACCESS_TOKEN paths are tested instead.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

SYN_KEY = "synthetic.SyntheticAdminSecret0000notreal"  # Master API key shape: {prefix}.{secret}
SYN_TOKEN = "SyntheticAccessToken-0000-not-real"
SYN_ENV = "SyntheticEnvKey00000001"


class Recorder:
    def __init__(self) -> None:
        self.hits: list[dict] = []
        self.lock = threading.Lock()

    def add(self, **kw) -> None:
        with self.lock:
            self.hits.append(kw)

    def take(self) -> list[dict]:
        with self.lock:
            out, self.hits = self.hits, []
        return out


def make_server(name: str, rec: Recorder, other: dict) -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # silence
            pass

        def do_GET(self):  # noqa: N802
            auth = self.headers.get("Authorization")
            rec.add(server=name, method="GET", path=self.path, headers=sorted(self.headers.keys()),
                    auth_scheme=(auth.split(" ", 1)[0] if auth else None),
                    auth_sha=(hashlib.sha256(auth.encode()).hexdigest()[:12] if auth else None))
            p = self.path
            if p.endswith("/redirect-cross/"):
                self._send(302, b"", {"Location": f"http://localhost:{other['B']}/api/v1/landed/"})
            elif p.endswith("/redirect-same/"):
                self._send(302, b"", {"Location": f"http://127.0.0.1:{other['B']}/api/v1/landed/"})
            elif p.endswith("/slow/"):
                time.sleep(2.5)
                self._send(200, b'{"slow": true}')
            elif p.endswith("/hang/"):
                time.sleep(30)
                self._send(200, b"{}")
            elif p.endswith("/missing/"):
                self._send(404, b'{"detail":"Not found."}')
            elif p.endswith("/leak/"):
                self._send(401, json.dumps({"detail": f"Invalid key {SYN_ENV} ser.SyntheticServerKey123456"}).encode())
            elif p.endswith("/big/"):
                self._send(200, b'{"x":"' + b"a" * 2_100_000 + b'"}')
            elif p.endswith("/notjson/"):
                self._send(200, b"<html>not json</html>")
            else:
                self._send(200, json.dumps({"ok": True, "server": name}).encode())

        def _send(self, code, body, headers=None):
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def profile_env(home: Path, cli_dir: str, extra: dict | None = None) -> dict:
    for sub in ("AppData/Roaming", "AppData/Local", ".config"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    env = {"SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"), "SYSTEMDRIVE": os.environ.get("SYSTEMDRIVE", "C:"),
           "PATH": os.pathsep.join([cli_dir, os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")]),
           "USERPROFILE": str(home), "HOME": str(home), "APPDATA": str(home / "AppData/Roaming"),
           "LOCALAPPDATA": str(home / "AppData/Local"), "XDG_CONFIG_HOME": str(home / ".config"),
           "TEMP": str(home), "TMP": str(home), "FLAGSMITH_NO_INPUT": "1"}
    env.update(extra or {})
    return env


def listing(*dirs: Path) -> set[str]:
    return {str(p) for d in dirs for p in d.rglob("*") if p.is_file()}


def tcp_remotes(pid: int) -> set[str]:
    """Best-effort: remote endpoints of TCP connections owned by pid (netstat sample)."""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    rem = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "TCP" and parts[-1] == str(pid):
            rem.add(parts[2])
    return rem


def children(pid: int) -> list[str]:
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              f"Get-CimInstance Win32_Process -Filter 'ParentProcessId={pid}' | "
                              "Select-Object -ExpandProperty Name"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ["<unavailable>"]
    return [x.strip() for x in out.splitlines() if x.strip()]


def run_cli(cli: str, args: list[str], env: dict, cwd: Path, observe: bool = False, timeout: float = 20) -> dict:
    p = subprocess.Popen([cli, *args], cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    remotes, kids = set(), []
    if observe:
        t_end = time.time() + 2.0
        time.sleep(0.4)
        kids = children(p.pid)
        while time.time() < t_end and p.poll() is None:
            remotes |= tcp_remotes(p.pid)
            time.sleep(0.1)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        return {"rc": "timeout", "stdout": out.decode("utf-8", "replace"), "stderr": err.decode("utf-8", "replace"),
                "remotes": sorted(remotes), "children": kids}
    return {"rc": p.returncode, "stdout": out.decode("utf-8", "replace"), "stderr": err.decode("utf-8", "replace"),
            "remotes": sorted(remotes), "children": kids}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cli")
    ap.add_argument("--json", type=Path)
    a = ap.parse_args()
    from referee import adapter as adapter_mod
    from referee.live import LiveError, ReadOnlyClient

    cli = a.cli or adapter_mod.resolve_cli("flagsmith")
    if not cli:
        print("flagsmith CLI not found on PATH; nothing verified.")
        return 2
    cli_dir = str(Path(cli).parent)
    version = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=20,
                             env=profile_env(Path(tempfile.mkdtemp(prefix="fs-ver-")), cli_dir)).stdout.strip()
    rec, ports = Recorder(), {}
    A, B = make_server("A", rec, ports), make_server("B", rec, ports)
    ports["A"], ports["B"] = A.server_address[1], B.server_address[1]
    url_a, url_b = f"http://127.0.0.1:{ports['A']}", f"http://localhost:{ports['B']}"
    work = Path(tempfile.mkdtemp(prefix="referee-cli-isolation-"))
    home, cwd = work / "home", work / "cwd"
    cwd.mkdir(parents=True)
    results: list[dict] = []

    def check(cid: str, boundary: str, expectation: str, ok: bool, observed: str) -> None:
        results.append({"id": cid, "boundary": boundary, "expected_safe_behaviour": expectation,
                        "result": "PASS" if ok else "FAIL", "observed": observed})

    def api(path: str, extra_env: dict | None = None, flags: list[str] | None = None, observe=False, where=None):
        rec.take()
        before = listing(home, where or cwd)
        r = run_cli(cli, ["api", path, "-X", "GET", *(flags or []), "--no-input"],
                    profile_env(home, cli_dir, extra_env), where or cwd, observe)
        r["hits"] = rec.take()
        r["new_files"] = sorted(listing(home, where or cwd) - before)
        return r

    # The CLI scopes credentials to hosts (observed): the generic FLAGSMITH_API_KEY / FLAGSMITH_ACCESS_TOKEN apply only
    # to api.flagsmith.com; another host needs FLAGSMITH_API_KEY_<HOST>_<PORT>. Synthetic host-scoped keys are used here.
    key_a = {f"FLAGSMITH_API_KEY_127_0_0_1_{ports['A']}": SYN_KEY}
    key_b = {f"FLAGSMITH_API_KEY_LOCALHOST_{ports['B']}": SYN_KEY + "-B"}
    key_env = key_a
    r = api("api/v1/ok/", {"FLAGSMITH_API_KEY": SYN_KEY, "FLAGSMITH_ACCESS_TOKEN": SYN_TOKEN}, ["--api-url", url_a])
    check("T0", "credential scoping: generic credentials and a non-default host",
          "the generic api.flagsmith.com credentials are not sent to another host (no request at all)",
          r["hits"] == [] and r["rc"] != 0 and "host-scoped" in r["stderr"],
          f"requests received: {len(r['hits'])}; rc={r['rc']}; message mentions host scoping: {'host-scoped' in r['stderr']}")
    # 1. destination precedence with real traffic: --api-url beats env and flagsmith.json
    (cwd / "flagsmith.json").write_text(json.dumps({"apiUrl": url_b}), encoding="utf-8")
    r = api("api/v1/slow/", {**key_a, **key_b, "FLAGSMITH_API_URL": url_b}, ["--api-url", url_a], observe=True)
    servers = sorted({h["server"] for h in r["hits"]})
    check("T1", "destination: flag vs env vs flagsmith.json",
          "only the --api-url server (A) is contacted", servers == ["A"],
          f"servers contacted: {servers}; rc={r['rc']}")
    check("T13", "network: TCP connections of the CLI process (sampled)",
          "only the loopback API server", all(x.startswith("127.0.0.1:") or x.startswith("[::1]:") for x in r["remotes"]),
          f"remote endpoints sampled: {r['remotes'] or ['none sampled']}")
    check("T14", "child processes", "the CLI starts no child process", r["children"] == [],
          f"children seen: {r['children'] or 'none'}")
    # 2/3. without the flag, env and then flagsmith.json redirect the CLI (why REFEREE pins the flag and isolates cwd)
    r = api("api/v1/ok/", {**key_a, **key_b, "FLAGSMITH_API_URL": url_b})
    check("T2", "destination: env override when no flag",
          "documented: FLAGSMITH_API_URL is used when --api-url is absent (REFEREE removes it and always passes the flag)",
          sorted({h["server"] for h in r["hits"]}) == ["B"], f"servers contacted: {sorted({h['server'] for h in r['hits']})}")
    r = api("api/v1/ok/", {**key_a, **key_b})
    check("T3", "destination: flagsmith.json in the working directory",
          "documented: flagsmith.json apiUrl is used when no flag/env (REFEREE runs the CLI in an empty temp dir)",
          sorted({h["server"] for h in r["hits"]}) == ["B"], f"servers contacted: {sorted({h['server'] for h in r['hits']})}")
    (cwd / "flagsmith.json").unlink()
    # 4. credential forms
    r = api("api/v1/ok/", key_env, ["--api-url", url_a])
    h0 = r["hits"][0] if r["hits"] else {}
    check("T4", "credential: FLAGSMITH_API_KEY",
          "sent as an Authorization header to the configured host, never in the URL",
          h0.get("auth_scheme") is not None and SYN_KEY not in h0.get("path", ""),
          f"scheme={h0.get('auth_scheme')}; key in URL: {SYN_KEY in h0.get('path', '')}")
    r = api("api/v1/ok/", {f"FLAGSMITH_ACCESS_TOKEN_127_0_0_1_{ports['A']}": SYN_TOKEN}, ["--api-url", url_a])
    h0 = r["hits"][0] if r["hits"] else {}
    check("T5", "credential: FLAGSMITH_ACCESS_TOKEN", "sent as an Authorization header",
          h0.get("auth_scheme") is not None, f"scheme={h0.get('auth_scheme')}")
    # 5. redirects
    r = api("api/v1/redirect-cross/", key_env, ["--api-url", url_a])
    at_b = [h for h in r["hits"] if h["server"] == "B"]
    sent_a = any(h["server"] == "A" and h["auth_sha"] for h in r["hits"])  # otherwise the check would be vacuous
    check("T6", "redirect to a different host (127.0.0.1 -> localhost)",
          "the authenticated request reaches A, and the credential is NOT sent to the other host",
          sent_a and all(h["auth_sha"] is None for h in at_b),
          f"A received authenticated request: {sent_a}; followed: {bool(at_b)}; Authorization at other host: {[h['auth_scheme'] for h in at_b]}; rc={r['rc']}")
    r = api("api/v1/redirect-same/", key_env, ["--api-url", url_a])
    landed = [h for h in r["hits"] if h["path"].endswith("/landed/")]
    sent_a = any(h["server"] == "A" and h["auth_sha"] for h in r["hits"])
    check("T7", "redirect to the same host name, different port (127.0.0.1:A -> 127.0.0.1:B)",
          "the authenticated request reaches A, and the credential is NOT sent to the other port",
          sent_a and all(h["auth_sha"] is None for h in landed),
          f"A received authenticated request: {sent_a}; followed: {bool(landed)}; Authorization at other port: {[h['auth_scheme'] for h in landed]}; rc={r['rc']}")
    # 6. stdout/stderr separation and error line format (what REFEREE parses)
    r = api("api/v1/ok/", key_env, ["--api-url", url_a])
    try:
        body_ok = json.loads(r["stdout"]) == {"ok": True, "server": "A"}
    except ValueError:
        body_ok = False
    check("T8", "stdout/stderr on success", "the JSON body alone on stdout, nothing on stderr",
          body_ok and r["stderr"].strip() == "" and r["rc"] == 0, f"rc={r['rc']}; stderr bytes={len(r['stderr'])}")
    r = api("api/v1/missing/", key_env, ["--api-url", url_a])
    line = [ln for ln in r["stderr"].splitlines() if ln.startswith("Error:")]
    from referee.live import cli_status_line
    parsed = cli_status_line(r["stderr"])
    check("T9", "error format on 404", "non-zero exit; stderr status line parsed by REFEREE as (GET, url, 404)",
          r["rc"] not in (0, "timeout") and parsed is not None and parsed[0] == "GET" and parsed[2] == 404,
          f"rc={r['rc']}; status line: {line[-1][:80] if line else None}; stdout bytes={len(r['stdout'])}")
    # 7. REFEREE's own runner + client with the real CLI (api-url rewritten to loopback only for this check)
    os.environ.update(profile_env(home, cli_dir, {**key_env, "FLAGSMITH_API_URL": url_b}))
    real_runner = adapter_mod.make_runner([ROOT], allow_batch=False)

    def loopback_runner(argv, stdin):
        argv = [x if x != "https://api.flagsmith.com" else url_a for x in argv]
        return real_runner(argv, stdin)

    def classify(path_tail: str) -> str:
        c = ReadOnlyClient(runner=loopback_runner)
        c.secrets.add(SYN_ENV)
        original = c.adapter._run

        def run(argv, stdin=None, known_secrets=()):  # point the allow-listed path at a loopback test route
            argv = list(argv)
            argv[1] = f"api/v1/{path_tail}/"
            return original(argv, stdin, known_secrets=known_secrets)
        c.adapter._run = run
        try:
            c.get("experiment", env=SYN_ENV, experiment=1)
            return "ok"
        except LiveError as e:
            return f"{e.kind}|{e.detail}"
    rec.take()
    out = classify("ok")
    srv = sorted({h["server"] for h in rec.take()})
    check("T10", "REFEREE runner: routing env stripped, flag pinned",
          "with FLAGSMITH_API_URL=B in REFEREE's environment, only A is contacted and the call succeeds",
          out == "ok" and srv == ["A"], f"result={out}; servers={srv}")
    # T11a/T11d: on an HTTP error the real CLI reports the URL it called. Here that is the loopback test server, which
    # is off REFEREE's destination policy, so the correct, safe classification is 'isolation' (not not_found/auth).
    for cid, tail, want in (("T11a", "missing", "isolation"), ("T11b", "notjson", "invalid_json"),
                            ("T11c", "big", "too_large"), ("T11d", "leak", "isolation")):
        got = classify(tail)
        kind, _, detail = got.partition("|")
        leaked = SYN_ENV in detail or "SyntheticServerKey" in detail or SYN_KEY in detail
        check(cid, f"REFEREE classification of real CLI output ({tail})",
              f"kind '{want}', and no synthetic secret in the message", kind == want and not leaked,
              f"kind={kind}; secret in message: {leaked}")
    # timeout and process termination through REFEREE's runner
    saved = adapter_mod.TIMEOUT_SECONDS
    adapter_mod.TIMEOUT_SECONDS = 3
    t0 = time.time()
    got = classify("hang")
    took = time.time() - t0
    adapter_mod.TIMEOUT_SECONDS = saved
    alive = subprocess.run(["tasklist", "/FI", "IMAGENAME eq flagsmith.exe"], capture_output=True, text=True).stdout
    check("T12", "timeout and termination", "classified 'timeout' within the bound; no flagsmith process left running",
          got.startswith("timeout") and took < 10 and "flagsmith.exe" not in alive,
          f"result={got.split('|')[0]}; seconds={took:.1f}; leftover process: {'flagsmith.exe' in alive}")
    # files written by the CLI anywhere in the throwaway profile or working directories
    written = sorted({f for f in listing(home, cwd)})
    check("T15", "unexpected file writes", "no file written to the profile or working directory",
          written == [], f"files: {[Path(f).name for f in written] or 'none'}")
    A.shutdown(); B.shutdown()
    shutil.rmtree(work, ignore_errors=True)

    summary = {"cli": Path(cli).name, "cli_version": version, "python": platform.python_version(),
               "os": platform.platform(), "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "checks": results,
               "limits": ["TCP observation is sampled netstat, not a firewall; DNS and UDP are not observed",
                          "keyring/browser login sessions not tested (synthetic env credentials only)",
                          "loopback uses http; TLS certificate handling of the CLI is not exercised"]}
    for x in results:
        print(f"{x['result']:4s} {x['id']:5s} {x['boundary']}\n           observed: {x['observed']}")
    print("\nLIMITS:\n- " + "\n- ".join(summary["limits"]))
    if a.json:
        a.json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0 if all(x["result"] == "PASS" for x in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
