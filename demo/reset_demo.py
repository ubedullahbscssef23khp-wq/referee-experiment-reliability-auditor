"""Create a fresh, disposable working copy of the synthetic demo app: demo-work/shop (git-ignored).

Run from the repository root:  python demo/reset_demo.py

The committed demo (demo/shop) is never modified. An existing demo-work/shop is replaced only if it carries the
marker file this script writes; any other directory there is left alone and the script stops. A previous demo report
(demo-work/audit.md) is removed only if it is a REFEREE report.
"""
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "demo" / "shop"
WORK = ROOT / "demo-work"
TARGET = WORK / "shop"
MARKER = ".referee-demo-copy"


def main() -> int:
    if TARGET.is_symlink() or (hasattr(TARGET, "is_junction") and TARGET.is_junction()):
        print(f"Refusing: {TARGET} is a link or junction.", file=sys.stderr)
        return 2
    if TARGET.exists():
        if not (TARGET / MARKER).is_file():
            print(f"Refusing: {TARGET} exists but was not created by this script (no {MARKER}).", file=sys.stderr)
            return 2
        shutil.rmtree(TARGET)
    WORK.mkdir(exist_ok=True)
    report = WORK / "audit.md"  # the demo's report; REFEREE never overwrites one, so a re-run needs it gone
    if report.is_file() and not report.is_symlink():
        if report.read_text(encoding="utf-8", errors="replace").startswith("# REFEREE audit report"):
            report.unlink()
        else:
            print(f"Note: {report.relative_to(ROOT).as_posix()} is not a REFEREE report; left in place.")
    shutil.copytree(SOURCE, TARGET)
    (TARGET / MARKER).write_text("Disposable copy of demo/shop created by demo/reset_demo.py\n", encoding="utf-8")
    print(f"Fresh demo copy: {TARGET.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
