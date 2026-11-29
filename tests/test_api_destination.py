"""Phase 1.6 Batch A: API destination trust policy.

REFEREE itself has no HTTP client: every Flagsmith request is made by the external `flagsmith` CLI, and live requests
are disabled. These tests cover REFEREE's own decisions -- the destination it passes (`--api-url`) and how it
classifies a destination the CLI reports. They do NOT prove the real CLI's destination isolation (URL precedence,
user-level settings, redirects), which remains unverified."""
import pytest

import referee.live as live
from referee.live import LiveError, ReadOnlyClient, check_api_destination

APPROVED = [
    "https://api.flagsmith.com",
    "https://api.flagsmith.com/",
    "HTTPS://API.FLAGSMITH.COM",          # scheme and host are case-insensitive
    "https://api.flagsmith.com:443",      # explicit default port is the same destination
]

REJECTED = {
    "http-scheme": "http://api.flagsmith.com",
    "other-scheme": "ftp://api.flagsmith.com",
    "no-scheme": "api.flagsmith.com",
    "empty": "",
    "other-port": "https://api.flagsmith.com:8443",
    "invalid-port": "https://api.flagsmith.com:99999",
    "credentials": "https://user:pw@api.flagsmith.com",
    "host-as-userinfo": "https://api.flagsmith.com@evil.example",
    "lookalike-subdomain": "https://api.flagsmith.com.evil.example",
    "other-host": "https://evil.example/api.flagsmith.com",
    "trailing-dot": "https://api.flagsmith.com.",
    "idn-homoglyph": "https://аpi.flagsmith.com",       # Cyrillic a
    "punycode": "https://xn--pi-7ld.flagsmith.com",
    "percent-encoded-host": "https://api%2Eflagsmith.com",
    "backslash": "https://api.flagsmith.com\\@evil.example",
    "whitespace": "https://api.flagsmith.com /",
    "control-char": "https://api.flagsmith.com\r\nHost: evil",
    "loopback-v4": "https://127.0.0.1",
    "loopback-v6": "https://[::1]",
    "private": "https://10.0.0.5",
    "link-local": "https://169.254.169.254",
    "decimal-ip": "https://2130706433",
    "localhost": "https://localhost",
    "base-with-path": "https://api.flagsmith.com/api/v1",
    "base-with-query": "https://api.flagsmith.com/?x=1",
}


@pytest.mark.parametrize("url", APPROVED)
def test_approved_destinations(url):
    check_api_destination(url, base_only=True)


@pytest.mark.parametrize("url", list(REJECTED.values()), ids=list(REJECTED))
def test_rejected_destinations(url):
    with pytest.raises(LiveError) as e:
        check_api_destination(url, base_only=True)
    assert e.value.kind == "isolation"


def test_request_urls_may_carry_a_path_and_query_but_nothing_else_changes():
    check_api_destination("https://api.flagsmith.com/api/v1/environments/?project=1", base_only=False)
    with pytest.raises(LiveError):
        check_api_destination("https://evil.example/api/v1/environments/?project=1", base_only=False)


def _classify_line(url, code=404, method="GET"):
    return live._classify("error", f'{{"detail":"x"}}\nError: {method} {url} returned {code} Status\n')


@pytest.mark.parametrize("url", [
    "https://user:pw@evil.example/api/v1/x/",          # was classified as a generic "error" (P16-A1)
    "https://api.flagsmith.com@evil.example/x/",
    "https://[::1]/api/v1/x/",
    "https://169.254.169.254/latest/meta-data/",
    "http://api.flagsmith.com/api/v1/x/",
    "https://api.flagsmith.com.evil.example/x/",
])
def test_reported_off_policy_destination_is_isolation(url):
    assert _classify_line(url) == "isolation"


@pytest.mark.parametrize("url", ["https://api.flagsmith.com/api/v1/x/", "HTTPS://API.FLAGSMITH.COM/api/v1/x/",
                                 "https://api.flagsmith.com:443/api/v1/x/"])
def test_reported_approved_destination_is_classified_by_status(url):
    assert _classify_line(url, 404) == "not_found" and _classify_line(url, 401) == "auth"


def test_a_tampered_destination_constant_fails_closed_before_any_process(monkeypatch):
    calls = []
    monkeypatch.setattr(live, "API_URL", "https://evil.example")
    client = ReadOnlyClient(runner=lambda argv, stdin: calls.append(argv))
    with pytest.raises(LiveError) as e:
        client.get("experiment", env="SyntheticDevKey0000000001", experiment=20001)
    assert e.value.kind == "isolation" and calls == []
