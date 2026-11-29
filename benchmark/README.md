# REFEREE benchmark

Two questions, kept separate:
1. **Does REFEREE find the defects it claims to find, without false alarms?** This is measured automatically (`run_benchmark.py`).
2. **How much developer time does it save?** This needs people with a stopwatch, using the protocol below. No human timing has been recorded yet, so this project makes **no time-saved claim in minutes**.

## 1. Seeded-defect benchmark (automated)
```bash
python benchmark/run_benchmark.py --repeats 5 [--json results.json]
```
**The corpus** is 15 deterministic cases built from the synthetic demo app (`demo/`):
- **2 clean controls.** One of them has the wrong event name inside a comment, which must not be reported.
- **13 cases with one seeded defect each**, covering every rule family:
  - code: RF001, RF003 (×3), RF004, RF005, RF006;
  - code vs Flagsmith: LF001, LF002;
  - Flagsmith configuration: LF102, LF104, LF105, LF110.

Each case runs the complete audit, `referee experiment <app> --snapshot <dir> --json`, in-process and offline.

**Scoring** (expectations are fixed in the script before any run):
- **True positive:** the seeded rule reports a non-PASS result. Its status is shown, because a WARNING is weaker than a FAIL.
- **False negative:** the seeded rule reports PASS.
- **Unexpected FAIL or WARNING:** any rule that was not seeded reports FAIL or WARNING. Counted as a false positive.
- **Other UNKNOWN:** listed separately. These are knock-on effects, not errors.

**Result** (Windows 10, Python 3.14.3, REFEREE 0.1.0, 5 repeats per case, 2026-11-29):

| | |
|---|---|
| Seeded defects detected | **13 / 13** (11 as FAIL; RF004 and RF005 as heuristic WARNING) |
| False negatives | 0 |
| Unexpected FAIL / WARNING | 0 / 0 (clean controls: KEEP RUNNING, no FAIL or WARNING) |
| Knock-on UNKNOWNs | LF002 when the flag name is wrong (no comparable values); RF002 when a variation has no key |
| Machine time per full audit | per-case medians 28–62 ms (median of medians ≈ 32 ms); all 15 audits ≈ 0.6 s |

**Limits of this evidence:**
- The corpus was written by the same project as REFEREE, and each case is one small file. It shows that the rules catch the patterns they were designed for, and that clean controls stay quiet. It says **nothing** about accuracy on real-world repositories, where JSX, cross-file identity and dynamic event names lead to UNKNOWN results.
- Timings come from one machine and depend on repository size.

## 2. Manual-audit comparison (protocol; not yet run)
For the same experiment, a manual audit needs these steps across the Flagsmith dashboard and an editor:

| # | Manual step | REFEREE equivalent |
|---|---|---|
| 1 | Open the experiment; note the feature and status | LF100, header |
| 2 | Open the feature; list variation keys and values; check for missing or duplicate keys | LF101–LF103 |
| 3 | Check that the rollout allocates traffic only to existing variations | LF104 |
| 4 | Open the metric; note its event name; check it is attached to the experiment | LF105, LF106 |
| 5 | Check the warehouse connection status | LF110 |
| 6 | Search the code for `getExperimentFlag` / `useExperiment`; compare the flag name | LF001 |
| 7 | Find comparisons of the flag value; compare them with the variation values | LF002 |
| 8 | Search for `trackEvent`; compare each name with the metric event (case-sensitive, no `$`) | RF003 |
| 9 | Check that `identify` runs before the flag is read | RF004 |
| 10 | Check that the identity is stable (not random or time-based) | RF005 |
| 11 | Check that every exit path flushes events | RF006 |
| 12 | Check the installed SDK version in the lockfile | RF001 |
| 13 | Write up each problem with file and line | findings and `--report` |
| 14 | Fix, then re-check everything that changed | `--apply` (per-patch approval), automatic rescan |

**With REFEREE:**
- **Capture, once per experiment:** 3 or 4 read-only `flagsmith api` commands (REFEREE prints them).
- **Audit:** 1 command.
- **Approval:** 1 keystroke per patch. Undo is 1 command.

This counts steps; it does not measure time.

**Timing protocol** (to be run by people; record the results here and nowhere else):
1. Run `python demo/reset_demo.py`. Give the participant `demo-work/shop` and the contents of `demo/flagsmith-snapshot`, presented as a dashboard printout. Do not tell them where the defect is.
2. **Manual run:** the participant follows steps 1–14 above. Stop the clock when they have written down every problem and fixed it.
3. **REFEREE run:** after a fresh reset, the participant runs `referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot --apply --report <file>`. Stop the clock when the rescan is shown.
4. Record minutes, problems found, false reports, and whether the fix was correct, for each participant and each condition. Alternate which condition goes first. With fewer than 5 participants, report the individual times only, with no average and no claim.

| Participant | Condition order | Manual: minutes / found / false | REFEREE: minutes / found / false |
|---|---|---|---|
| (not yet run) | | | |
