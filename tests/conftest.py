import os
from pathlib import Path
import pytest

from referee.models import Status


def write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


def statuses(report, rule):
    return [x.status for x in report.findings if x.rule_id == rule]


def make_symlink(link: Path, target: Path, is_dir: bool = False) -> None:
    """Create a symlink, or skip the calling test if the OS does not allow it (Windows without
    Developer Mode/admin raises WinError 1314). Any other error is a real failure and propagates."""
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError as e:
        if getattr(e, "winerror", None) == 1314:
            pytest.skip("cannot create symlinks here: WinError 1314 (needs Windows Developer Mode or admin rights)")
        raise


def make_junction(link: Path, target: Path) -> None:
    """Create a Windows directory junction (no special privilege needed). Skips on non-Windows."""
    if os.name != "nt":
        pytest.skip("directory junctions exist only on Windows")
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


@pytest.fixture
def mk(tmp_path):
    return lambda files: write(tmp_path, files)


def hook_final_replace(monkeypatch, hook) -> None:
    """Install `hook(real, src, dst)` on every primitive that performs REFEREE's final replacement: os.replace and,
    on Windows when a fingerprint is enforced (Phase 1.6), approval._posix_rename. Each wraps its own real function;
    state kept in the hook's closure (call counters, attack logs) is shared across both."""
    from referee import approval
    real_replace = approval.os.replace
    monkeypatch.setattr(approval.os, "replace", lambda a, b: hook(real_replace, a, b))
    if hasattr(approval, "_posix_rename"):
        real_rename = approval._posix_rename
        monkeypatch.setattr(approval, "_posix_rename", lambda a, b: hook(real_rename, a, b))


# --- Phase 1.6: no test may reach a non-loopback network destination (in-process) -----------------------------------
_LOOPBACK_NAMES = {"localhost", "::1"}


def _is_loopback(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    return isinstance(host, str) and (host in _LOOPBACK_NAMES or host.startswith("127."))


@pytest.fixture(autouse=True)
def _no_external_network(monkeypatch):
    """Fails the test, before any packet or DNS query, on a connection or name lookup that is not loopback. Covers
    this process only; subprocesses are covered by the decoy-CLI run documented in PHASE_1_6_TEST_EVIDENCE.md."""
    import socket

    def guard(host) -> None:
        if not _is_loopback(host):
            raise AssertionError(f"test attempted a non-loopback network operation to {host!r}")

    real_connect, real_connect_ex, real_gai = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo

    def connect(self, address):
        if isinstance(address, tuple):
            guard(address[0])
        return real_connect(self, address)

    def connect_ex(self, address):
        if isinstance(address, tuple):
            guard(address[0])
        return real_connect_ex(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if host is not None:
            guard(host)
        return real_gai(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
