"""The demo check and the benchmark are acceptance gates (CI runs both). These tests prove that the demo is repeatable,
and that a benchmark regression (a missed seeded defect or an unexpected alarm) produces a non-zero exit code."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_demo_journey_passes_and_is_repeatable(capsys):
    demo = load("demo/verify_demo.py", "verify_demo")
    assert demo.main() == 0
    first = capsys.readouterr().out
    assert demo.main() == 0
    second = capsys.readouterr().out
    for out in (first, second):
        assert "DEMO CHECK: PASSED" in out and "Verdict: INVALID -> KEEP RUNNING" in out
    committed = (ROOT / "demo" / "shop" / "src" / "checkout.js").read_text(encoding="utf-8")
    assert "trackEvent('Order_Completed')" in committed  # the committed demo app is never modified


@pytest.fixture
def bench(monkeypatch, tmp_path):
    mod = load("benchmark/run_benchmark.py", "run_benchmark")
    monkeypatch.setattr(sys, "argv", ["run_benchmark.py", "--repeats", "1", "--json", str(tmp_path / "b.json")])
    return mod


def test_benchmark_passes_on_current_rules(bench, capsys):
    assert bench.main() == 0
    out = capsys.readouterr().out
    assert '"false_negatives": 0' in out and '"true_positives": 13' in out


@pytest.mark.parametrize("case,expected", [
    pytest.param("clean-control", {"RF003"}, id="missed-defect-fails"),
    pytest.param("event-name-case", set(), id="unexpected-alarm-fails"),
])
def test_benchmark_regression_exits_non_zero(bench, monkeypatch, capsys, case, expected):
    repl, edits, _ = bench.CASES[case]
    monkeypatch.setitem(bench.CASES, case, (repl, edits, expected))
    assert bench.main() == 1
