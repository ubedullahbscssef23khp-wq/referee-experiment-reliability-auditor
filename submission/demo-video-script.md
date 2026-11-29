# Demo video script (2–3 minutes)

Everything shown is the working product on the **synthetic** demo, run offline. Nothing in this script needs a Flagsmith account, network access or credentials.

## Before recording (rehearsal checklist)
- [ ] `python -m pip install -e ".[dev]"` has been run in the environment you record from, and `referee --help` works.
- [ ] Run `python demo/verify_demo.py` and check that it ends with `DEMO CHECK: PASSED`.
- [ ] Run `python demo/reset_demo.py` for a fresh `demo-work/shop`. Run it again before every take.
- [ ] Use a terminal at least 120 columns wide with a large font. Open `demo-work/shop/src/checkout.js` in an editor beside it.
- [ ] Nothing on screen shows credentials, other projects, or local folders you don't want public. Record only the terminal and the editor.

## Sequence
| Time | On screen | Narration (suggested) |
|---|---|---|
| 0:00–0:15 | `demo-work/shop/src/checkout.js` | "Flagsmith decides experiments from the events your code sends. If the code sends the wrong event, the experiment silently counts nothing, and the dashboard can't tell you why." |
| 0:15–0:35 | `demo/flagsmith-snapshot/metric-5001.json`, then `docs/flagsmith-snapshot.md` (the capture command) | "REFEREE audits the code against the experiment's real Flagsmith configuration: flag, variations, metric event, rollout, warehouse. You capture it with the official Flagsmith CLI, using read-only GETs. This demo uses a synthetic snapshot, and REFEREE makes no network calls itself." |
| 0:35–1:15 | `referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot` | Point at the SYNTHETIC banner, `LF106 … counts event 'order_completed'` and `FAIL RF003 … src/checkout.js:14` with its evidence line. "The metric in Flagsmith counts `order_completed`. The code sends `Order_Completed`. Matching is case-sensitive, so every conversion is lost. Verdict: INVALID." |
| 1:15–1:45 | `referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot --apply`, then type **n** | "REFEREE proposes a one-line fix, but it never changes code on its own. I type n, and nothing changes." Show the file unchanged in the editor. |
| 1:45–2:10 | The same command plus `--report demo-work/audit.md`, then type **y** | "Now I approve it. REFEREE backs up the file, applies exactly the approved change, and rescans: INVALID becomes KEEP RUNNING, with one FAIL resolved. REFEREE never picks a winner; that stays in Flagsmith." |
| 2:10–2:30 | `demo-work/audit.md` in the editor; `python benchmark/run_benchmark.py` summary; `referee undo demo-work/shop` | "The report records the Flagsmith data used, the evidence, the approval and the rescan. On 15 synthetic benchmark cases it found all 13 seeded defects, with no false alarms, in about 30–60 ms per audit. Undo restores the original byte for byte." |

## Exact commands, in order
```bash
python demo/reset_demo.py
referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot
referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot --apply                               # type n
referee experiment demo-work/shop --snapshot demo/flagsmith-snapshot --apply --report demo-work/audit.md   # type y
python benchmark/run_benchmark.py --repeats 3
referee undo demo-work/shop
```

**Expected results:**
| Command | Expected result |
|---|---|
| audit (dry run) | `FINAL VERDICT: INVALID`, exit 1 |
| `--apply`, answer `n` | `rejected.` and `Nothing approved; no files changed.`, exit 1 |
| `--apply`, answer `y` | `Applied: src/checkout.js`, then `Verdict: INVALID -> KEEP RUNNING` and `FAIL findings: 1 -> 0`, then `Report written: …`, exit 0 |
| benchmark | `"true_positives": 13`, `"false_negatives": 0`, `"unexpected_fail": 0` |
| undo | `Restored: src/checkout.js` |

## Optional: real Flagsmith capture (only with your own account, off camera for secrets)
If you want to show real Flagsmith data:
- Set `FLAGSMITH_ENVIRONMENT` **before** recording, so the key never appears on screen.
- Run the capture commands that REFEREE prints, into a folder outside the repository.
- Audit a repository against that snapshot.

Do not show the snapshot files on screen: `feature.json` lists feature owners, including their email addresses. A real-account capture and audit was verified on 2026-11-29 (`docs/security/real-account-and-cli-verification.md`), but rehearse it first. If it fails on the day, use the synthetic demo above.

## Backup procedure
If anything misbehaves while recording:
1. Run `python demo/reset_demo.py` and retake.
2. If a step still fails, run `python demo/verify_demo.py`. It prints the full transcript of all four steps and can be recorded instead.

## Disclosures to say on camera (one sentence each, in the closing segment)
- "The benchmark is synthetic: 15 seeded cases we wrote, not real-world accuracy."
- "The real-snapshot audit used real Flagsmith configuration against a synthetic demo application."
- "It is fully tested on Windows with Python 3.14; 12 tests are skipped there for symlink-permission and POSIX-only reasons."
- "Live mode is disabled; the Flagsmith CLI's isolation is only partially verified."
- "REFEREE is experimental and not production-ready."

## Claims that must not be made
- **Live connection:** "REFEREE connects to Flagsmith live". Live mode is disabled. You may say "REFEREE audited a snapshot of a real Flagsmith experiment, captured read-only with the Flagsmith CLI": that is verified.
- **Time saved:** "saves X minutes or hours". No human timing has been measured.
- **Accuracy:** "accurate on real projects", "catches all experiment bugs", "100% detection". The benchmark is a small synthetic corpus written by this project.
- **Readiness:** "production-ready", "secure", "fully autonomous" or "AI-powered analysis". REFEREE is deterministic, and every change needs a human.
- **Statistics:** "REFEREE decides the winner" or "computes significance". Flagsmith does that.
- **Platforms:** "cross-platform". The suite has run only on Windows with Python 3.14: locally on Windows 10, and in CI on a GitHub Windows runner (run #1 passed). Linux and macOS have not run it.
