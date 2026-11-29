"""REFEREE seeded-defect benchmark: detection and machine time on a deterministic synthetic corpus.

Usage (from the repository root):  python benchmark/run_benchmark.py [--repeats N] [--json OUT.json]

What it measures:
- detection: for each case, the defect seeded on purpose must produce a non-PASS finding of the expected rule
  (true positive), or it is a false negative;
- false alarms: any FAIL or WARNING from a rule that was not seeded is counted as a false positive;
- machine time: wall-clock time of one complete audit (`referee experiment <repo> --snapshot <dir> --json`,
  in-process) per case, as the median of N repeats.

What it does NOT measure: how long a person needs. See benchmark/README.md for the manual protocol.

The corpus is written by the same project that wrote REFEREE. It shows that the rules catch the patterns they were
built for, and that clean controls stay quiet. It is not evidence of accuracy on real-world repositories.
Expected results are fixed below, before any run, and are never adjusted to match the output.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import platform
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from referee import __version__, cli  # noqa: E402

DEMO = ROOT / "demo"
GOOD_EVENT = "flagsmith.trackEvent('order_completed');"


# Each case: name -> (code replacements, snapshot edits, expected rules that must be non-PASS).
# Base = the demo app with its defect corrected (a clean, fully instrumented checkout).
CASES: dict[str, tuple[list[tuple[str, str]], dict, set[str]]] = {
    "clean-control": ([], {}, set()),
    "clean-control-commented-wrong-event": (
        [(GOOD_EVENT, GOOD_EVENT + "\n  // flagsmith.trackEvent('Order_Completed');")], {}, set()),
    "event-name-case": ([(GOOD_EVENT, "flagsmith.trackEvent('Order_Completed');")], {}, {"RF003"}),
    "event-name-differs": ([(GOOD_EVENT, "flagsmith.trackEvent('purchase');")], {}, {"RF003"}),
    "reserved-event-name": ([(GOOD_EVENT, "flagsmith.trackEvent('$order_completed');")], {}, {"RF003"}),
    "flag-name-differs": ([("getExperimentFlag('checkout_cta_copy')", "getExperimentFlag('checkout_cta')")], {},
                          {"LF001"}),
    "variation-value-differs": ([("cta.value === 'pay_now'", "cta.value === 'paynow'")], {}, {"LF002"}),
    "identify-after-flag": ([("  await flagsmith.identify(user.id);\n  const cta = await flagsmith.getExperimentFlag('checkout_cta_copy');",
                              "  const cta = await flagsmith.getExperimentFlag('checkout_cta_copy');\n  await flagsmith.identify(user.id);")],
                            {}, {"RF004"}),
    "random-identity": ([("flagsmith.identify(user.id)", "flagsmith.identify(crypto.randomUUID())")], {}, {"RF005"}),
    "exit-without-flush": ([("  await flagsmith.flushEvents();\n  return order.id;", "  process.exit(0);")], {}, {"RF006"}),
    "old-sdk-locked": ([], {"lock_version": "3.0.0"}, {"RF001"}),
    "keyless-variation": ([], {"feature": lambda f: {**f, "multivariate_options": [
        {**f["multivariate_options"][0], "key": None}]}}, {"LF102"}),
    "metric-not-linked": ([], {"metric": lambda m: {**m, "experiments": []}}, {"LF105"}),
    "rollout-unknown-variation": ([], {"experiment": lambda e: {**e, "experiment_rollout": {
        **e["experiment_rollout"], "multivariate_feature_state_values": [
            {"multivariate_feature_option": 4999, "percentage_allocation": 50.0}]}}}, {"LF104"}),
    "no-warehouse": ([], {"warehouses": lambda w: []}, {"LF110"}),
}


def build(case: str, base: Path) -> tuple[Path, Path]:
    repl, snap_edits, _ = CASES[case]
    shop, snap = base / case / "shop", base / case / "snapshot"
    shutil.copytree(DEMO / "shop", shop)
    shutil.copytree(DEMO / "flagsmith-snapshot", snap)
    src = shop / "src" / "checkout.js"
    text = src.read_text(encoding="utf-8").replace("flagsmith.trackEvent('Order_Completed');", GOOD_EVENT)
    text = text.replace("  // Deliberate defect for the demo: the Flagsmith metric counts 'order_completed' (all lower case).\n", "")
    for old, new in repl:
        assert text.count(old) == 1, (case, old)
        text = text.replace(old, new)
    src.write_text(text, encoding="utf-8")
    if "lock_version" in snap_edits:
        lock = shop / "package-lock.json"
        lock.write_text(lock.read_text(encoding="utf-8").replace('"12.4.1"', f'"{snap_edits["lock_version"]}"')
                        .replace('"^12.4.0"', f'"{snap_edits["lock_version"]}"'), encoding="utf-8")
        pkg = shop / "package.json"
        pkg.write_text(pkg.read_text(encoding="utf-8").replace('"^12.4.0"', f'"{snap_edits["lock_version"]}"'),
                       encoding="utf-8")
    for key, fname in (("feature", "feature.json"), ("metric", "metric-5001.json"), ("experiment", "experiment.json"),
                       ("warehouses", "warehouse-connections.json")):
        if key in snap_edits:
            p = snap / fname
            p.write_text(json.dumps(snap_edits[key](json.loads(p.read_text(encoding="utf-8")))), encoding="utf-8")
    return shop, snap


def audit(shop: Path, snap: Path) -> tuple[float, dict]:
    out = io.StringIO()
    t0 = time.perf_counter()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        cli.main(["experiment", str(shop), "--snapshot", str(snap), "--json"])
    return time.perf_counter() - t0, json.loads(out.getvalue())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--json", type=Path)
    a = ap.parse_args()
    rows, tp, fn, fp_fail, fp_warn = [], 0, 0, 0, 0
    with tempfile.TemporaryDirectory(prefix="referee-bench-") as tmp:
        for case in CASES:
            shop, snap = build(case, Path(tmp))
            times, data = [], None
            for _ in range(a.repeats):
                dt, data = audit(shop, snap)
                times.append(dt)
            findings = [i["finding"] for i in data["items"]]
            expected = CASES[case][2]
            open_rules = {x["rule_id"] for x in findings if x["status"] != "PASS"}
            hits = expected & open_rules
            misses = expected - open_rules
            extra_fail = sorted({x["rule_id"] for x in findings if x["status"] == "FAIL" and x["rule_id"] not in expected})
            extra_warn = sorted({x["rule_id"] for x in findings if x["status"] == "WARNING" and x["rule_id"] not in expected})
            unknown = sorted({x["rule_id"] for x in findings if x["status"] == "UNKNOWN" and x["rule_id"] not in expected})
            tp, fn, fp_fail, fp_warn = tp + len(hits), fn + len(misses), fp_fail + len(extra_fail), fp_warn + len(extra_warn)
            status_of = {x["rule_id"]: x["status"] for x in findings if x["rule_id"] in hits and x["status"] != "PASS"}
            rows.append({"case": case, "expected": sorted(expected), "detected": sorted(f"{r}:{status_of[r]}" for r in hits),
                         "missed": sorted(misses),
                         "unexpected_fail": extra_fail, "unexpected_warning": extra_warn, "other_unknown": unknown,
                         "verdict": data["verdict"]["verdict"], "median_ms": round(statistics.median(times) * 1000, 1),
                         "max_ms": round(max(times) * 1000, 1)})
    seeded = sum(len(c[2]) for c in CASES.values())
    summary = {"referee_version": __version__, "python": platform.python_version(), "platform": platform.platform(),
               "cases": len(CASES), "seeded_defects": seeded, "repeats_per_case": a.repeats,
               "true_positives": tp, "false_negatives": fn, "unexpected_fail": fp_fail, "unexpected_warning": fp_warn,
               "median_audit_ms": round(statistics.median(r["median_ms"] for r in rows), 1),
               "total_median_ms": round(sum(r["median_ms"] for r in rows), 1)}
    print(f"{'case':38s} {'expected':9s} {'detected (status)':18s} {'missed':7s} {'extra FAIL/WARN':16s} {'other UNKNOWN':14s} {'verdict':13s} median ms")
    for r in rows:
        extra = ",".join(r["unexpected_fail"] + r["unexpected_warning"]) or "-"
        print(f"{r['case']:38s} {','.join(r['expected']) or '-':9s} {','.join(r['detected']) or '-':18s} "
              f"{','.join(r['missed']) or '-':7s} {extra:16s} {','.join(r['other_unknown']) or '-':14s} {r['verdict']:13s} {r['median_ms']}")
    print("\n" + json.dumps(summary, indent=2))
    if a.json:
        a.json.write_text(json.dumps({"summary": summary, "cases": rows}, indent=2), encoding="utf-8")
    return 1 if (fn or fp_fail or fp_warn) else 0  # a regression in detection or false alarms fails the run


if __name__ == "__main__":
    raise SystemExit(main())
