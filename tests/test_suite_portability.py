"""Phase 1.4.3: the suite itself must run on every supported pytest/Windows combination.

pytest stores the running test's id in the PYTEST_CURRENT_TEST environment variable ("<nodeid> (setup|call|teardown)").
On Windows a value over 32,767 characters raises ValueError, which turns the test into an error. pytest < 9.2 (and
pytest >= 9.2 with parametrize_long_str_id_strategy=legacy) embeds long string parameters in auto-generated ids in
full, so a multi-kilobyte hostile input used as a parameter needs an explicit id."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WINDOWS_ENV_VALUE_LIMIT = 32_767
SUFFIX = " (teardown)"  # longest suffix pytest appends


def test_every_test_id_fits_the_windows_environment_limit_with_legacy_ids():
    p = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                        "-o", "parametrize_long_str_id_strategy=legacy", "tests"],
                       cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=300)
    ids = [ln for ln in p.stdout.splitlines() if "::" in ln]
    assert p.returncode == 0 and len(ids) > 600, (p.returncode, p.stdout[-500:], p.stderr[-500:])
    too_long = sorted({i.split("[")[0] for i in ids if len(i) + len(SUFFIX) > WINDOWS_ENV_VALUE_LIMIT})
    assert not too_long, f"give these parametrized tests explicit short ids: {too_long}"
