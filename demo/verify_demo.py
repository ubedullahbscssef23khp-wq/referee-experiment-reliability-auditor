"""Non-interactive check that the demo journey works end to end (for judges, CI and the recording rehearsal).

Run from the repository root:  python demo/verify_demo.py

It works on a fresh temporary copy of demo/shop and runs the real `referee` command code in this sequence:
1. audit with the Flagsmith snapshot (dry run);
2. --apply with the answer "n" (denied);
3. --apply with "y" plus --report;
4. undo.

The answers are typed by a scripted terminal (the same seam the tests use). In the demo video a person types them.
The script prints a transcript and exits non-zero if any step does not behave as documented.
"""
import contextlib
import io
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from referee import cli  # noqa: E402

SNAP = ROOT / "demo" / "flagsmith-snapshot"
BROKEN, FIXED = "trackEvent('Order_Completed')", "trackEvent('order_completed')"


class ScriptedTerminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def step(title: str, argv: list[str], answer: str | None = None) -> tuple[int, str]:
    print(f"\n$ referee {' '.join(argv)}" + (f"      [typed: {answer!r}]" if answer is not None else ""))
    out = io.StringIO()
    old = sys.stdin
    sys.stdin = ScriptedTerminal(answer + "\n") if answer is not None else old
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = cli.main(argv)
    finally:
        sys.stdin = old
    text = out.getvalue()
    print(text.rstrip())
    print(f"[{title}: exit {rc}]")
    return rc, text


def main() -> int:
    problems = []
    with tempfile.TemporaryDirectory(prefix="referee-demo-") as tmp:
        shop = Path(tmp) / "shop"
        shutil.copytree(ROOT / "demo" / "shop", shop)
        src = shop / "src" / "checkout.js"
        original = src.read_bytes()
        report = Path(tmp) / "audit-report.md"
        base = ["experiment", str(shop), "--snapshot", str(SNAP)]

        rc, out = step("1 audit (dry run)", base)
        if rc != 1 or "FAIL   ] RF003" not in out or src.read_bytes() != original:
            problems.append("step 1: expected INVALID with an RF003 FAIL and no change")
        rc, out = step("2 denied", base + ["--apply"], "n")
        if rc != 1 or "Nothing approved" not in out or src.read_bytes() != original:
            problems.append("step 2: a denied patch must change nothing")
        rc, out = step("3 approved", base + ["--apply", "--report", str(report)], "y")
        if rc != 0 or FIXED not in src.read_text() or "Verdict: INVALID -> KEEP RUNNING" not in out:
            problems.append("step 3: expected the patch applied and the rescan INVALID -> KEEP RUNNING")
        if not report.is_file():
            problems.append("step 3: report not written")
        else:
            print("\n--- report (first lines) ---\n" + "\n".join(report.read_text(encoding="utf-8").splitlines()[:16]))
        rc, out = step("4 undo", ["undo", str(shop)])
        if rc != 0 or src.read_bytes() != original:
            problems.append("step 4: undo must restore the original bytes")
    print("\nDEMO CHECK: " + ("PASSED (all 4 steps behaved as documented)" if not problems else "FAILED"))
    for p in problems:
        print("  - " + p)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
