"""Phase 1.6 Batch A: end-to-end through REFEREE's REAL subprocess runner against a loopback-only server.

A stand-in `flagsmith` CLI (a Python script behind a .cmd launcher; Windows only) fetches from a synthetic HTTP server
bound to 127.0.0.1 and prints results in the real CLI's format (body, then `Error: GET <url> returned <NNN> ...`).
This proves REFEREE's process handling, timeouts, size limits, classification, redaction and its reaction to a
REPORTED off-policy destination. It says nothing about the real Flagsmith CLI's destination handling, which remains
unverified. All credentials are synthetic."""
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import referee.adapter as adapter_mod
from referee.live import LiveError, ReadOnlyClient

pytestmark = pytest.mark.skipif(os.name != "nt", reason="the stand-in CLI uses a Windows .cmd launcher")

KEY = "SyntheticDevKey0000000001"
SECRET = "Api-Key SyntheticSecret1234567890"
FAKE_CLI = r'''
import json, os, sys, urllib.error, urllib.request
args = sys.argv[1:]
path, api_url = args[1], args[args.index("--api-url") + 1]
url = os.environ["FAKE_SERVER"] + "/" + os.environ["FAKE_ROUTE"]
try:
    with urllib.request.urlopen(url, timeout=30) as r:
        sys.stdout.write(r.read().decode())
        sys.exit(0)
except urllib.error.HTTPError as e:
    body = e.read().decode(errors="replace")
    final = e.geturl() if os.environ.get("FAKE_REPORT_FINAL") else api_url + "/" + path
    sys.stderr.write(body + "\nError: GET " + final + " returned " + str(e.code) + " " + str(e.reason) + "\n")
    sys.exit(1)
'''


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        route = self.path.strip("/")
        port = self.server.server_address[1]
        if route == "ok":
            self._send(200, json.dumps({"id": 20001}).encode())
        elif route in ("401", "403", "404", "429", "500"):
            self._send(int(route), json.dumps({"detail": f"denied for {KEY} ({SECRET})"}).encode())
        elif route == "badjson":
            self._send(200, b"<html>not json")
        elif route == "big":
            self._send(200, b"[" + b"0," * 1_100_000 + b"0]")
        elif route == "slow":
            time.sleep(3)
            self._send(200, b"{}")
        elif route == "redirect-off-host":
            self._send(302, headers=[("Location", f"http://localhost:{port}/404")])
        elif route == "redirect-loop":
            self._send(302, headers=[("Location", f"http://127.0.0.1:{port}/redirect-loop")])
        elif route == "redirect-no-location":
            self._send(302)
        else:
            self._send(404)


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    assert httpd.server_address[0] == "127.0.0.1"
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def client(tmp_path, monkeypatch, server):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "fake_cli.py").write_text(FAKE_CLI)
    (bindir / "flagsmith.cmd").write_text(f'@echo off\r\n"{sys.executable}" "{bindir / "fake_cli.py"}" %*\r\n')
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("FAKE_SERVER", server)
    runner = adapter_mod.make_runner([tmp_path / "repo"], allow_batch=True)  # .cmd launcher: test stand-in only

    def get(route, report_final=False):
        monkeypatch.setenv("FAKE_ROUTE", route)
        if report_final:
            monkeypatch.setenv("FAKE_REPORT_FINAL", "1")
        return ReadOnlyClient(runner=runner).get("experiment", env=KEY, experiment=20001)
    return get


def test_success_through_a_real_process(client):
    assert client("ok") == {"id": 20001}


@pytest.mark.parametrize("route,kind", [("401", "auth"), ("403", "permission"), ("404", "not_found"),
                                        ("429", "rate_limited"), ("500", "server_error"),
                                        ("badjson", "invalid_json"), ("big", "too_large")])
def test_failures_are_classified(client, route, kind):
    with pytest.raises(LiveError) as e:
        client(route)
    assert e.value.kind == kind


def test_secrets_in_the_response_and_url_never_reach_the_error(client):
    with pytest.raises(LiveError) as e:
        client("401")
    text = str(e.value) + e.value.detail
    assert KEY not in text and "SyntheticSecret1234567890" not in text and e.value.kind == "auth"


def test_timeout_is_classified(client, monkeypatch):
    """Through a .cmd launcher the 1 s timeout is not a hard bound: subprocess.run waits for the child holding the
    pipes (the documented Windows launcher limitation, which is why live mode refuses launchers)."""
    monkeypatch.setattr(adapter_mod, "TIMEOUT_SECONDS", 1)
    start = time.perf_counter()
    with pytest.raises(LiveError) as e:
        client("slow")
    assert e.value.kind == "timeout" and time.perf_counter() - start < 20


def test_redirect_to_another_host_is_an_isolation_failure(client):
    with pytest.raises(LiveError) as e:
        client("redirect-off-host", report_final=True)
    assert e.value.kind == "isolation"


@pytest.mark.parametrize("route", ["redirect-loop", "redirect-no-location"])
def test_broken_redirects_never_succeed(client, route):
    with pytest.raises(LiveError) as e:
        client(route)
    assert e.value.kind == "http_error"


def test_the_network_guard_allows_loopback_and_blocks_everything_else(server):
    with socket.create_connection(("127.0.0.1", int(server.rsplit(":", 1)[1])), timeout=5):
        pass
    with pytest.raises(AssertionError, match="non-loopback"):
        socket.create_connection(("203.0.113.1", 443), timeout=1)  # TEST-NET-3: blocked before any packet
    with pytest.raises(AssertionError, match="non-loopback"):
        socket.getaddrinfo("example.com", 443)                       # blocked before any DNS query
