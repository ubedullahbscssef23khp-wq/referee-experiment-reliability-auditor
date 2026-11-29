"""Phase 1.4 live experiment audit. No test makes a real Flagsmith request: every test uses a fake runner,
and an autouse guard makes any real subprocess call fail the test.

Responses follow the live shapes (OpenAPI-documented fields) with synthetic keys, identifiers and timestamps."""
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import referee.adapter as adapter_mod
import referee.live as live_mod
from referee import cli
from referee.live import (MAX_COMPARISONS_PER_FILE, MAX_ENV_PAGES, MAX_FLAG_VARS, MAX_RESPONSE_BYTES, LiveError,
                          ReadOnlyClient, audit, lf002_variation_references, retrieve)
from referee.verdict import build_verdict
from referee.models import Status, Verdict
from referee.scanner import Context, Source

FX = Path(__file__).parent.parent / "fixtures"
DEV, PROD = "SyntheticDevKey0000000001", "SyntheticPrdKey0000000002"
P, E, FEAT, MET = 10001, 20001, 30001, 40001

ENVS = {"count": 2, "next": None, "previous": None, "results": [
    {"id": 50001, "name": "Development", "api_key": DEV, "project": P},
    {"id": 50002, "name": "Production", "api_key": PROD, "project": P}]}
EXPERIMENT = {"id": E, "name": "Synthetic checkout experiment", "hypothesis": "h", "status": "running",
              "feature": {"id": FEAT, "name": "checkout_button_copy", "type": "MULTIVARIATE", "initial_value": "control",
                          "multivariate_options": [{"id": 60001, "key": "buy_now"}]},
              "metrics": [{"id": 70001, "metric": MET, "metric_name": "Checkout completed", "aggregation": "occurrence",
                           "direction": "up", "expected_direction": "increase", "created_at": "2026-01-01T00:00:00Z"}],
              "experiment_rollout": {"enabled": True, "rollout_percentage": 100.0,
                                     "feature_state_value": {"type": "string", "value": "control"},
                                     "multivariate_feature_state_values": [{"multivariate_feature_option": 60001,
                                                                            "percentage_allocation": 50.0}],
                                     "audience": {"match": "any", "segments": []}},
              "created_at": "x", "updated_at": "x", "started_at": "2026-01-01T01:00:00Z", "ended_at": None,
              "rollout_decision": None, "rollout_variant": None}
FEATURE = {"id": FEAT, "name": "checkout_button_copy", "type": "MULTIVARIATE", "default_enabled": True,
           "initial_value": "control", "project": P, "is_archived": False,
           "multivariate_options": [{"id": 60001, "uuid": "u", "key": "buy_now", "type": "unicode",
                                     "string_value": "buy_now", "integer_value": None, "boolean_value": None,
                                     "default_percentage_allocation": 0.0}]}
METRIC = {"id": MET, "name": "Checkout completed", "aggregation": "occurrence", "direction": "up",
          "definition": {"event": "checkout_completed", "version": 1},
          "experiments": [{"id": E, "name": "Synthetic checkout experiment", "status": "running"}]}
WAREHOUSE = [{"id": 80001, "warehouse_type": "flagsmith", "status": "connected", "status_detail": None,
              "name": "wh", "config": {"password": "hunter2-SECRET"}, "total_events_received": 224}]


def paths(env=DEV):
    return {f"api/v1/environments/?project={P}": ENVS,
            f"api/v1/environments/{DEV}/experiments/{E}/": EXPERIMENT,
            f"api/v1/environments/{PROD}/experiments/{E}/": 404,
            f"api/v1/projects/{P}/features/{FEAT}/": FEATURE,
            f"api/v1/environments/{env}/experiment-metrics/{MET}/": METRIC,
            f"api/v1/environments/{env}/warehouse-connections/": WAREHOUSE}


class Fake:
    """Records every argv; answers by path. An int answer is an HTTP error, a str is a raw body."""

    def __init__(self, table):
        self.table, self.calls = table, []

    def __call__(self, argv, stdin):
        self.calls.append(list(argv))
        ans = self.table.get(argv[2], 404)
        if isinstance(ans, BaseException):
            raise ans
        if isinstance(ans, int):
            err = (f'{{"detail":"nope"}}\nError: GET https://api.flagsmith.com/{argv[2]} returned {ans} Status\n')
            return subprocess.CompletedProcess(argv, 1, "", err)
        body = ans if isinstance(ans, str) else json.dumps(ans)
        return subprocess.CompletedProcess(argv, 0, body, "")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a test tried to run a real process / network request")
    monkeypatch.setattr(adapter_mod, "default_runner", boom)
    monkeypatch.setattr(subprocess, "run", boom)


def run(table, project=P, exp=E, env=None):
    fake = Fake(table)
    client = ReadOnlyClient(runner=fake)
    return retrieve(client, project, exp, env), fake, client


def fails(report):
    return {(i.finding.rule_id, i.finding.title) for i in report.items if i.finding.status == Status.FAIL}


def by_rule(report, rule):
    return [i.finding for i in report.items if i.finding.rule_id == rule]


# --- retrieval ----------------------------------------------------------------------------------
def test_valid_retrieval_reads_verified_configuration():
    cfg, fake, _ = run(paths())
    assert cfg.environment_name == "Development" and cfg.experiment.status == "running"
    assert [(o.id, o.key, o.value) for o in cfg.feature.multivariate_options] == [(60001, "buy_now", "buy_now")]
    assert [m.event for m in cfg.metrics] == ["checkout_completed"]
    assert cfg.warehouses[0].status == "connected"
    for argv in fake.calls:  # every request is an explicit, body-less GET
        assert argv[1] == "api" and argv[3:5] == ["-X", "GET"]
        assert not {"-F", "-f", "--input", "--field", "--raw-field", "-H"} & set(argv)


def test_warehouse_secrets_are_not_retained():
    cfg, _, _ = run(paths())
    assert "hunter2" not in repr(cfg.warehouses)
    report, _ = audit(cfg, FX / "live_experiment")
    assert "hunter2" not in report.model_dump_json()


def test_missing_experiment_is_not_found():
    t = paths(); t[f"api/v1/environments/{DEV}/experiments/{E}/"] = 404
    with pytest.raises(LiveError) as e:
        run(t)
    assert e.value.kind == "not_found"


@pytest.mark.parametrize("code,kind", [(401, "auth"), (403, "permission"), (429, "rate_limited"),
                                       (500, "server_error"), (503, "server_error"), (418, "http_error")])
def test_http_errors_are_classified_without_retry(code, kind):
    t = paths(); t[f"api/v1/environments/?project={P}"] = code
    with pytest.raises(LiveError) as e:
        run(t)
    assert e.value.kind == kind
    fake = Fake(t)
    with pytest.raises(LiveError):
        retrieve(ReadOnlyClient(runner=fake), P, E)
    assert len(fake.calls) == 1  # no retry loop


def _err(stderr):
    fake = lambda argv, stdin: subprocess.CompletedProcess(argv, 1, "", stderr)
    with pytest.raises(LiveError) as e:
        ReadOnlyClient(runner=fake).get("experiment", env=DEV, experiment=E)
    return e.value.kind


def test_status_comes_from_the_cli_line_not_the_body():
    url = f"https://api.flagsmith.com/api/v1/environments/{DEV}/experiments/{E}/"
    # Phase 1.4.1 defect: a 500 whose body mentions "returned 404" was classified not_found
    assert _err(f'{{"detail":"upstream returned 404 for x"}}\nError: GET {url} returned 500 Internal\n') == "server_error"
    # a body line imitating the CLI cannot win: the CLI's own line comes last
    assert _err(f"Error: GET {url} returned 404 Not Found\nError: GET {url} returned 503 Unavailable\n") == "server_error"
    # no structured status line: never guessed from words like 'unauthorized' or 'not logged in'
    assert _err('{"detail":"Unauthorized: not logged in (401)"}\n') == "error"


@pytest.mark.parametrize("line", [
    pytest.param("Error: GET https://evil.example/api/v1/x/ returned 404 Not Found", id="other-host"),
    pytest.param("Error: GET http://api.flagsmith.com/api/v1/x/ returned 404 Not Found", id="plain-http"),
    pytest.param("Error: POST https://api.flagsmith.com/api/v1/x/ returned 404 Not Found", id="other-method"),
])
def test_cli_reporting_another_destination_is_an_isolation_failure(line):
    assert _err(line + "\n") == "isolation"


def test_timeout_is_classified():
    t = paths(); t[f"api/v1/projects/{P}/features/{FEAT}/"] = subprocess.TimeoutExpired("flagsmith", 60)
    with pytest.raises(LiveError) as e:
        run(t)
    assert e.value.kind == "timeout"


def test_invalid_json_is_rejected():
    t = paths(); t[f"api/v1/environments/{DEV}/experiments/{E}/"] = "<html>not json"
    with pytest.raises(LiveError) as e:
        run(t)
    assert e.value.kind == "invalid_json"


@pytest.mark.parametrize("mutate", [
    lambda x: x.update(status="archived"),          # unknown enum value
    lambda x: x.update(id="20001"),                   # wrong type (no silent coercion)
    lambda x: x.pop("feature"),                     # missing required field
    lambda x: x.update(metrics=None),               # null required value
])
def test_unknown_experiment_schema_is_rejected(mutate):
    t = paths(); exp = copy.deepcopy(EXPERIMENT); mutate(exp)
    t[f"api/v1/environments/{DEV}/experiments/{E}/"] = exp
    with pytest.raises(LiveError) as e:
        run(t)
    assert e.value.kind == "schema"


def test_unexpected_top_level_shape_is_rejected():
    t = paths(); t[f"api/v1/environments/{DEV}/experiments/{E}/"] = [EXPERIMENT]
    with pytest.raises(LiveError) as e:
        run(t)
    assert e.value.kind == "schema"


def test_variation_missing_key_field_is_schema_error():
    t = paths(); feat = copy.deepcopy(FEATURE); del feat["multivariate_options"][0]["key"]
    t[f"api/v1/projects/{P}/features/{FEAT}/"] = feat
    with pytest.raises(LiveError) as e:
        run(t)
    assert e.value.kind == "schema"


def test_feature_id_mismatch_is_rejected():
    t = paths(); feat = copy.deepcopy(FEATURE); feat["id"] = 999
    t[f"api/v1/projects/{P}/features/{FEAT}/"] = feat
    with pytest.raises(LiveError, match="feature id mismatch"):
        run(t)


def test_metric_id_mismatch_is_rejected():
    t = paths(); m = copy.deepcopy(METRIC); m["id"] = 1
    t[f"api/v1/environments/{DEV}/experiment-metrics/{MET}/"] = m
    with pytest.raises(LiveError, match="metric id mismatch"):
        run(t)


def test_pagination_is_followed_and_bounded():
    t = paths()
    page1 = {"count": 2, "next": "x", "previous": None, "results": [ENVS["results"][1]]}
    page2 = {"count": 2, "next": None, "previous": "x", "results": [ENVS["results"][0]]}
    t[f"api/v1/environments/?project={P}"] = page1
    t[f"api/v1/environments/?page=2&project={P}"] = page2
    cfg, _, _ = run(t)
    assert cfg.environment_name == "Development"
    endless = {"count": 999, "next": "x", "previous": None, "results": [ENVS["results"][1]]}
    t = paths(); t[f"api/v1/environments/?project={P}"] = endless
    for page in range(2, 20):
        t[f"api/v1/environments/?page={page}&project={P}"] = endless
    fake = Fake(t)
    with pytest.raises(LiveError):
        retrieve(ReadOnlyClient(runner=fake), P, E)
    assert sum("environments/?" in c[2] for c in fake.calls) == MAX_ENV_PAGES


@pytest.mark.parametrize("body", [
    pytest.param("[" * 200_000 + "]" * 200_000, id="deep-nesting"),          # RecursionError in json.loads
    pytest.param('{"id": ' + "9" * 5000 + "}", id="int-over-digit-limit"),   # plain ValueError, not JSONDecodeError
    pytest.param("", id="empty-body"),
    pytest.param("﻿{}", id="bom-prefixed"),
])
def test_malformed_json_is_a_controlled_error(body):
    t = paths(); t[f"api/v1/environments/{DEV}/experiments/{E}/"] = body
    with pytest.raises(LiveError) as e:
        run(t)
    assert e.value.kind == "invalid_json"


def test_total_request_limit(monkeypatch):
    monkeypatch.setattr(live_mod, "MAX_REQUESTS", 3)
    fake = Fake(paths())
    with pytest.raises(LiveError) as e:
        retrieve(ReadOnlyClient(runner=fake), P, E)
    assert e.value.kind == "limit" and len(fake.calls) == 3


def test_metric_limit_is_checked_before_any_metric_request():
    t = paths(); exp = copy.deepcopy(EXPERIMENT)
    exp["metrics"] = [dict(exp["metrics"][0], metric=1000 + i) for i in range(live_mod.MAX_METRICS + 1)]
    t[f"api/v1/environments/{DEV}/experiments/{E}/"] = exp
    fake = Fake(t)
    with pytest.raises(LiveError) as e:
        retrieve(ReadOnlyClient(runner=fake), P, E)
    assert e.value.kind == "limit" and not any("experiment-metrics" in c[2] for c in fake.calls)


def test_time_budget_stops_before_the_next_request():
    now = [0.0]
    fake = Fake(paths())

    def slow(argv, stdin):  # each request "takes" 120 s of the 300 s budget
        now[0] += 120
        return fake(argv, stdin)
    with pytest.raises(LiveError) as e:
        retrieve(ReadOnlyClient(runner=slow, clock=lambda: now[0]), P, E)
    assert e.value.kind == "limit" and "time budget" in e.value.detail and len(fake.calls) == 3


def test_limits_never_become_unknown_findings(monkeypatch):
    # requests: environments, experiment (Development), feature, metric, warehouse = 5;
    # with 4 allowed, the warehouse read hits the limit, which must abort, not become a warehouse UNKNOWN
    monkeypatch.setattr(live_mod, "MAX_REQUESTS", 4)
    fake = Fake(paths())
    with pytest.raises(LiveError) as e:
        retrieve(ReadOnlyClient(runner=fake), P, E)
    assert e.value.kind == "limit" and len(fake.calls) == 4 and "warehouse" not in fake.calls[-1][2]


def test_response_size_limit():
    t = paths(); t[f"api/v1/environments/{DEV}/experiments/{E}/"] = " " * (MAX_RESPONSE_BYTES + 1)
    with pytest.raises(LiveError) as e:
        run(t)
    assert e.value.kind == "too_large"


# --- GET-only enforcement -----------------------------------------------------------------------
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "get"])
def test_non_get_methods_are_rejected_before_any_process(method):
    fake = Fake(paths())
    with pytest.raises(LiveError) as e:
        ReadOnlyClient(runner=fake).request(method, "experiment", env=DEV, experiment=E)
    assert e.value.kind == "forbidden_operation" and fake.calls == []


@pytest.mark.parametrize("endpoint,params", [
    ("start", {"env": DEV, "experiment": E}),                     # not on the allow-list
    ("experiment", {"env": "../projects", "experiment": E}),      # path traversal
    ("experiment", {"env": DEV, "experiment": "20001/start"}),      # smuggled sub-path
    ("experiment", {"env": "a b", "experiment": E}),
    ("experiment", {"env": DEV}),                                 # missing parameter (was an uncaught KeyError)
    ("feature", {}),                                              # all parameters missing
    ("warehouses", {"env": DEV, "page": 2}),                      # unexpected extra parameter
])
def test_unlisted_endpoints_and_bad_params_are_rejected(endpoint, params):
    fake = Fake(paths())
    with pytest.raises(LiveError) as e:
        ReadOnlyClient(runner=fake).get(endpoint, **params)
    assert e.value.kind == "forbidden_operation" and fake.calls == []


# --- redaction ----------------------------------------------------------------------------------
def test_environment_key_never_appears_in_errors_logs_or_reports():
    t = paths(); t[f"api/v1/environments/{DEV}/warehouse-connections/"] = 403
    cfg, _, client = run(t)
    assert cfg.warehouses is None and DEV not in (cfg.warehouse_error or "")
    report, _ = audit(cfg, FX / "live_experiment")
    dump = report.model_dump_json()
    assert DEV not in dump and PROD not in dump and "<environment>" in dump
    t = paths(); t[f"api/v1/projects/{P}/features/{FEAT}/"] = 500
    with pytest.raises(LiveError) as e:
        run(t)
    t2 = paths(); t2[f"api/v1/environments/{DEV}/experiment-metrics/{MET}/"] = 500
    with pytest.raises(LiveError) as e2:
        run(t2)
    assert DEV not in str(e2.value) and "returned 500" in e2.value.detail


# --- configuration audit ------------------------------------------------------------------------
def test_duplicate_variation_keys_fail():
    t = paths(); feat = copy.deepcopy(FEATURE)
    feat["multivariate_options"].append({**feat["multivariate_options"][0], "id": 60002, "string_value": "other"})
    t[f"api/v1/projects/{P}/features/{FEAT}/"] = feat
    report, _ = audit(run(t)[0], FX / "live_experiment")
    assert ("LF103", "Duplicate variation keys") in fails(report)


def test_null_variation_key_fails_and_empty_variations_fail():
    t = paths(); feat = copy.deepcopy(FEATURE); feat["multivariate_options"][0]["key"] = None
    t[f"api/v1/projects/{P}/features/{FEAT}/"] = feat
    assert ("LF102", "Live variation has no key") in fails(audit(run(t)[0], FX / "live_experiment")[0])
    feat["multivariate_options"] = []
    t[f"api/v1/projects/{P}/features/{FEAT}/"] = feat
    assert ("LF101", "Experiment flag has no variations") in fails(audit(run(t)[0], FX / "live_experiment")[0])


def test_metric_association_mismatch_fails():
    t = paths(); m = copy.deepcopy(METRIC); m["experiments"] = [{"id": 1, "name": "other", "status": "running"}]
    t[f"api/v1/environments/{DEV}/experiment-metrics/{MET}/"] = m
    assert ("LF105", "Metric association mismatch") in fails(audit(run(t)[0], FX / "live_experiment")[0])


def test_missing_metric_event_is_unknown_not_pass():
    t = paths(); m = copy.deepcopy(METRIC); m["definition"] = {"version": 2}
    t[f"api/v1/environments/{DEV}/experiment-metrics/{MET}/"] = m
    report, _ = audit(run(t)[0], FX / "live_experiment")
    assert [x.status for x in by_rule(report, "LF106")] == [Status.UNKNOWN]
    assert all(x.status != Status.PASS or "Event/metric match" != x.title for x in by_rule(report, "RF003"))


@pytest.mark.parametrize("wh,status", [([], Status.FAIL), ([{**WAREHOUSE[0], "status": "errored"}], Status.FAIL),
                                       ([{**WAREHOUSE[0], "status": "created"}], Status.UNKNOWN), (403, Status.UNKNOWN)])
def test_warehouse_evidence(wh, status):
    t = paths(); t[f"api/v1/environments/{DEV}/warehouse-connections/"] = wh
    report, _ = audit(run(t)[0], FX / "live_experiment")
    assert [x.status for x in by_rule(report, "LF110")] == [status]
    assert report.verdict.verdict != Verdict.SHIP_ELIGIBLE


# --- repository vs live -------------------------------------------------------------------------
def test_demo_fixture_detects_event_case_mismatch_against_live_metric():
    report, combined = audit(run(paths())[0], FX / "live_experiment")
    rf003 = [x for x in by_rule(report, "RF003") if x.status == Status.FAIL]
    assert rf003 and rf003[0].file == "src/checkout.js" and rf003[0].line == 13
    assert rf003[0].meta == {"fix": "replace_literal", "old": "Checkout_Completed", "new": "checkout_completed"}
    assert [x.status for x in by_rule(report, "LF001")] == [Status.PASS]
    assert [(x.status, x.heuristic) for x in by_rule(report, "LF002")] == [(Status.PASS, True)]
    assert report.verdict.verdict == Verdict.INVALID and report.synthetic_repository


def test_rf002_unknown_is_answered_only_by_verified_live_keys(mk):
    report, _ = audit(run(paths())[0], FX / "live_experiment")
    assert not by_rule(report, "RF002")  # keys verified live (LF103 PASS)
    t = paths(); feat = copy.deepcopy(FEATURE); feat["multivariate_options"][0]["key"] = None
    t[f"api/v1/projects/{P}/features/{FEAT}/"] = feat
    report, _ = audit(run(t)[0], FX / "live_experiment")
    assert [x.status for x in by_rule(report, "RF002")] == [Status.UNKNOWN]  # not verified live: kept
    root = mk({"s.sh": "flagsmith feature variant add checkout_button_copy --value x --weight 0\n"})
    assert ("RF002", "Variation has no key") in fails(audit(run(paths())[0], root)[0])  # repo FAIL always kept


def test_flag_name_mismatch_fails_with_proposed_fix():
    report, _ = audit(run(paths())[0], FX / "valid")  # reads 'checkout_button', live feature is checkout_button_copy
    lf001 = by_rule(report, "LF001")
    assert [(x.status, x.title) for x in lf001] == [(Status.FAIL, "Live experiment flag never read")]
    assert lf001[0].meta["new"] == "checkout_button_copy" and lf001[0].fixable


def test_flag_case_mismatch(mk):
    root = mk({"a.js": "await flagsmith.identify(u);\nconst f = await flagsmith.getExperimentFlag('Checkout_Button_Copy');\n"})
    report, _ = audit(run(paths())[0], root)
    assert ("LF001", "Experiment flag case mismatch") in fails(report)


def test_dynamic_flag_and_variation_references_are_unknown(mk):
    root = mk({"a.js": "await flagsmith.identify(u);\nconst flag = await flagsmith.getExperimentFlag('checkout_button_copy');\n"
                       "if (flag.value === wanted) {}\nconst g = await flagsmith.getExperimentFlag(name);\n"})
    report, _ = audit(run(paths())[0], root)
    assert Status.UNKNOWN in [x.status for x in by_rule(report, "LF002")]
    assert ("LF001", "Dynamic experiment flag name") in {(x.rule_id, x.title) for x in by_rule(report, "LF001")}
    assert all(i.provenance == "unknown" for i in report.items if i.finding.status == Status.UNKNOWN)


def test_variation_value_and_key_confusion(mk):
    t = paths(); feat = copy.deepcopy(FEATURE); feat["multivariate_options"][0]["string_value"] = "Buy now!"
    t[f"api/v1/projects/{P}/features/{FEAT}/"] = feat
    root = mk({"a.js": "const flag = await flagsmith.getExperimentFlag('checkout_button_copy');\n"
                       "if (flag.value === 'buy_now') {}\nif ('green' == flag.value) {}\n"})
    titles = {x.title for x in by_rule(audit(run(t)[0], root)[0], "LF002")}
    assert {"Compares a variation key, not its value", "Variation value not in live configuration"} <= titles


DECL = "const flag = await flagsmith.getExperimentFlag('checkout_button_copy');\n"
MB = 1_000_000  # the scanner's per-file read limit


def lf002_on(text, rel="a.js"):
    ctx = Context(Path("."), [Source(rel, text)], [], {})
    return lf002_variation_references(run(paths())[0])(ctx)


@pytest.mark.parametrize("rel,build", [
    pytest.param("a.js", lambda: DECL + "a" * MB, id="long-token-old-superlinear-case"),
    pytest.param("a.js", lambda: DECL + "a" * MB + " == flag.value", id="long-token-before-comparison"),
    pytest.param("a.js", lambda: DECL + "flag.value " * (MB // 11), id="many-value-occurrences"),
    pytest.param("a.js", lambda: DECL + "flag.value === 'x';" * (MB // 19), id="many-comparisons"),
    pytest.param("a.js", lambda: DECL + "flag.value === '" + "a" * MB, id="unterminated-quote"),
    pytest.param("a.js", lambda: DECL + "'" + "a" * MB + "' == flag.value", id="long-quoted-operand-before"),
    pytest.param("a.js", lambda: DECL + "$a" * (MB // 2) + ".value == 1", id="dollar-identifier-spam"),
    pytest.param("a.js", lambda: DECL * (MB // len(DECL)), id="many-declarations"),
    pytest.param("a.js", lambda: "const a = " + "b." * (MB // 2), id="long-member-chain"),
    pytest.param("s.sh", lambda: "flagsmith feature variant add checkout_button_copy --value x " * (MB // 60),
                 id="shell-many-variant-adds"),
    pytest.param("s.sh", lambda: "flagsmith feature variant add checkout_button_copy --key \"" + "a" * MB,
                 id="shell-unterminated-key"),
])
def test_lf002_is_linear_on_hostile_input(rel, build):
    """Linearity, measured load-insensitively (Phase 1.5): time at 1/4 size vs full size, back to back, best of two.
    Linear growth gives ~4x (measured 0.1-4.1x across these cases), quadratic ~16x; the limit is 7x, plus an absolute
    15 s ceiling at full size. A fixed 2 s wall-clock bound failed twice in full-suite runs on a heavily loaded machine
    (3.6 s) while the case takes 1.4 s in isolation. The pre-1.4.2 super-linear code took 15.6 s for the first case at
    only 20 KB, so it fails at any machine load. Limit: a quadratic component smaller than about half of the runtime
    at 1 MB may not be detected.

    Phase 2.2 closure: measured with process CPU time (time.process_time), best of three. LF002 is pure CPU work in this
    process (no I/O, no sleeping, no threads), so CPU time measures exactly the algorithmic cost the ratio is about,
    while wall-clock time also counts time the OS gives to other processes. A full-suite run once measured 7.04x by
    wall clock for a case that measures about 4x in isolation (108 trials, max 6.45x); the 7x limit and the 15 s
    ceiling are unchanged, and a quadratic case (about 16x) exceeds the limit on every measurement."""
    text = build()
    quarter = text[:len(text) // 4]

    def timed(t):
        best = float("inf")
        for _ in range(3):
            start = time.process_time()
            lf002_on(t, rel)
            best = min(best, time.process_time() - start)
        return best
    t_quarter, t_full = timed(quarter), timed(text)
    assert t_full < 15.0, (t_quarter, t_full)
    assert t_full < 0.5 or t_full / max(t_quarter, 0.05) < 7, (t_quarter, t_full)


def test_lf002_behaviour_is_preserved():
    def titles(text):
        return [(x.title, x.line) for x in lf002_on(text)]
    assert titles(DECL + "if (flag.value === 'Buy now') {}\n")[0][0] == "Variation value not in live configuration"
    assert titles(DECL + "if ('buy_now' !== flag.value) {}\n") == [("Compares a live variation value", 2)]
    assert titles(DECL + "flag.valueOf() == 'x'\n")[0][0] == "Variation references"     # not `.value`
    assert titles("if (flag.value == 'zzz') {}\n" + DECL)[0][0] == "Variation references"  # before declaration
    assert titles(DECL + "if (flag.value == `a${b}`) {}\n")[0][0] == "Dynamic variation comparison"
    assert titles(DECL + "x = flag.value;\n")[0][0] == "Variation references"            # assignment, not comparison


def test_lf002_comparison_cap_is_reported_not_silent():
    out = lf002_on(DECL + "flag.value === 'buy_now';\n" * (MAX_COMPARISONS_PER_FILE + 5))
    assert sum(x.title == "Compares a live variation value" for x in out) == MAX_COMPARISONS_PER_FILE
    assert any(x.status == Status.UNKNOWN and x.title == "Variation comparison limit reached" for x in out)


# --- LF002 operand boundaries (corrective patch): a literal inside a larger expression is never a PASS ----------
def lf002_results(code):
    return [(x.status, x.title, x.line) for x in lf002_on(DECL + code)]


@pytest.mark.parametrize("code", [
    pytest.param("ok = flag.value === 'buy_now'.slice(0, 3);", id="review-method-call"),
    pytest.param("ok = flag.value === 'buy_now' + suffix;", id="review-concat-right"),
    pytest.param("ok = prefix + 'buy_now' == flag.value;", id="review-concat-left"),
    pytest.param("ok = flag.value === 'buy_now'[0];", id="review-index"),
    pytest.param("ok = flag.value === 'buy_now'+suffix;", id="concat-no-space"),
    pytest.param("ok = flag.value === ('buy_now' + x);", id="concat-in-parens"),
    pytest.param("ok = flag.value === ('buy_now').trim();", id="parens-then-member"),
    pytest.param("ok = flag.value === 'buy_now' as Copy;", id="ts-as"),
    pytest.param("ok = flag.value === 'buy_now' in obj;", id="in-operator"),
    pytest.param("ok = flag.value === 'buy_now'?.length;", id="optional-member"),
    pytest.param("ok = flag.value === 'buy_now'`x`;", id="tagged-template"),
    pytest.param("ok = flag.value === 'buy_now' / 2;", id="division"),
    pytest.param("ok = flag.value === 'buy_now' < z;", id="relational"),
    pytest.param("ok = typeof flag.value === 'buy_now';", id="typeof-flag-side"),
    pytest.param("ok = x + flag.value === 'buy_now';", id="concat-flag-side-left"),
    pytest.param("ok = 'buy_now' === flag.value + x;", id="concat-flag-side-right"),
    pytest.param("ok = !flag.value === 'buy_now';", id="unary-flag-side"),
    pytest.param("ok = obj.flag.value === 'buy_now';", id="member-flag-side"),
    pytest.param("ok = 'buy_now' === flag.value.trim();", id="flag-side-member-call"),
    pytest.param("ok = !'buy_now' === flag.value;", id="unary-literal-side"),
    pytest.param("ok = foo('buy_now') === flag.value;", id="call-literal-side"),
    pytest.param("foo // (\n('buy_now') === flag.value;", id="line-comment-hides-call"),
    pytest.param("ok = 'buy_now\n' === flag.value;", id="unterminated-string"),
    pytest.param("ok = flag.value === 'buy_now", id="unterminated-at-eof"),
    pytest.param("ok = flag.value === `buy_now${x}`;", id="template-with-substitution"),
])
def test_literal_in_larger_expression_is_never_pass(code):
    res = lf002_results(code)
    assert res and all(s != Status.PASS for s, _, _ in res), res
    assert any(s == Status.UNKNOWN for s, _, _ in res) or res[0][1] == "Variation references", res


@pytest.mark.parametrize("code,line", [
    pytest.param("if (flag.value === 'buy_now') {}", 2, id="fwd-in-if"),
    pytest.param("if ('buy_now' === flag.value) {}", 2, id="back-in-if"),
    pytest.param("const ok = flag.value === 'buy_now';", 2, id="fwd-assignment"),
    pytest.param("const ok = 'buy_now' == flag.value;", 2, id="back-assignment"),
    pytest.param("return flag.value !== 'control';", 2, id="return-control-value"),
    pytest.param("return 'buy_now' === flag.value;", 2, id="return-back"),
    pytest.param("ok = flag.value === ('buy_now');", 2, id="fwd-parens"),
    pytest.param("ok = (('buy_now')) === flag.value;", 2, id="back-double-parens"),
    pytest.param("x = flag.value === 'buy_now' ? a : b;", 2, id="conditional"),
    pytest.param("x = flag.value === 'buy_now' && y;", 2, id="logical-and"),
    pytest.param("x = a || 'buy_now' === flag.value;", 2, id="logical-or-back"),
    pytest.param("x = a ?? flag.value === 'buy_now';", 2, id="nullish-before-flag"),
    pytest.param("fn(flag.value === \"buy_now\", 1);", 2, id="double-quotes-arg"),
    pytest.param("ok = flag.value === `buy_now`;", 2, id="plain-template"),
    pytest.param("const f = () => 'buy_now' === flag.value;", 2, id="arrow-body"),
    pytest.param("if (\n  flag.value ===\n    'buy_now'\n) {}", 3, id="multiline-fwd"),
    pytest.param("if (\n  'buy_now'\n  === flag.value\n) {}", 4, id="multiline-back"),
    pytest.param("if (flag.value /* a */ === /* b */ 'buy_now') {}", 2, id="block-comments"),
    pytest.param("ok = flag.value === 'buy_now' // trailing\nnext();", 2, id="line-comment-after"),
    pytest.param("ok = flag.value === 'buy_now'\nnext()", 2, id="asi-no-semicolon"),
    pytest.param("ok = flag.value === 'buy_now'", 2, id="end-of-file"),
    pytest.param("ok = 'buy_now' === flag.value === other;", 2, id="left-assoc-first-comparison"),
])
def test_standalone_literal_comparisons_still_pass(code, line):
    res = lf002_results(code)
    assert (Status.PASS, "Compares a live variation value", line) in res, res
    assert all(s != Status.FAIL for s, _, _ in res), res


@pytest.mark.parametrize("code,want", [
    pytest.param("ok = flag.value === 'a)b; c';", "a)b; c", id="delimiters-inside-string"),
    pytest.param("ok = \"it's\" === flag.value;", "it's", id="other-quote-inside-string"),
    pytest.param("ok = flag.value === 'x == flag.value';", "x == flag.value", id="comparison-text-inside-string"),
])
def test_string_contents_are_not_expression_tokens(code, want):
    res = lf002_on(DECL + code)
    fails = [x for x in res if x.status == Status.FAIL]
    assert len(fails) == 1 and f"'{want}'" in fails[0].explanation, [(x.status, x.explanation) for x in res]
    assert not any(x.status == Status.PASS for x in res)


def test_chained_comparison_checks_only_the_real_operands():
    res = lf002_results("ok = 'bad' == flag.value == 'buy_now';")  # parsed as ('bad' == flag.value) == 'buy_now'
    assert (Status.FAIL, "Variation value not in live configuration", 2) in res
    assert (Status.UNKNOWN, "Dynamic variation comparison", 2) in res and Status.PASS not in [s for s, _, _ in res]


# --- LF002 comments and strings (final correctness patch): text that is not code never yields a comparison ------
@pytest.mark.parametrize("code", [
    pytest.param("// if (flag.value === 'buy_now') {}", id="line-comment"),
    pytest.param("x(); // if (flag.value === 'other') {}", id="trailing-line-comment"),
    pytest.param("/* if (flag.value === 'buy_now') {} */", id="block-comment"),
    pytest.param("/*\n * if (flag.value === 'buy_now') {}\n */", id="multiline-block-comment"),
    pytest.param("const s = \"if (flag.value === 'buy_now') {}\";", id="double-quoted-string"),
    pytest.param("const s = 'it\\'s: flag.value === \\'buy_now\\'';", id="escaped-quotes-in-string"),
    pytest.param("const s = `flag.value === 'buy_now'`;", id="template-text"),
    pytest.param("const r = /flag.value === 'buy_now'/;", id="regex-literal"),
])
def test_comparison_text_outside_code_creates_no_comparison(code):
    res = lf002_results(code)
    assert [t for _, t, _ in res] == ["Variation references"], res  # i.e. no static reference found


@pytest.mark.parametrize("code,want", [
    pytest.param("/* note */ if (flag.value === 'buy_now') {}", (Status.PASS, "Compares a live variation value", 2),
                 id="block-comment-before"),
    pytest.param("if (flag.value === 'buy_now') {} // flag.value === 'other'", (Status.PASS, "Compares a live variation value", 2),
                 id="line-comment-after"),
    pytest.param("if (flag.value /* x */ === // y\n 'buy_now') {}", (Status.PASS, "Compares a live variation value", 2),
                 id="comments-between-operands"),
    pytest.param("const s = \"flag.value === 'x'\"; if (flag.value === 'buy_now') {}",
                 (Status.PASS, "Compares a live variation value", 2), id="string-on-same-line"),
    pytest.param("const t = `a ${x} b`; if ('buy_now' === flag.value) {}", (Status.PASS, "Compares a live variation value", 2),
                 id="template-on-same-line"),
    pytest.param("if (flag.value === 'it\\'s') {}", (Status.FAIL, "Variation value not in live configuration", 2),
                 id="escaped-quote-in-real-literal"),
])
def test_real_comparisons_next_to_comments_and_strings_are_kept(code, want):
    assert lf002_results(code) == [want]


def test_comparison_inside_template_substitution_is_conservative():
    res = lf002_results("const s = `${flag.value === 'buy_now' ? 'a' : 'b'}`;")
    assert res and all(s == Status.UNKNOWN for s, _, _ in res), res


@pytest.mark.parametrize("code", [
    pytest.param("const s = 'never closed\nif (flag.value === 'buy_now') {}", id="unterminated-string"),
    pytest.param("const el = <p>Don't</p>;\nif (flag.value === 'buy_now') {}", id="jsx-apostrophe"),
])
def test_comparison_in_ambiguous_lexical_context_is_unknown(code):
    res = lf002_results(code)
    assert res == [(Status.UNKNOWN, "Comparison in ambiguous lexical context", 3)], res


# --- LF002 caps (corrective patch): incomplete analysis is always an explicit UNKNOWN -----------------------
CMP_OK = "flag.value === 'buy_now';\n"


def _cap_titles(out):
    return [x.title for x in out]


@pytest.mark.parametrize("n,truncated", [(MAX_COMPARISONS_PER_FILE - 1, False), (MAX_COMPARISONS_PER_FILE, False),
                                         (MAX_COMPARISONS_PER_FILE + 1, True)], ids=["below", "at", "above"])
def test_comparison_cap_boundaries(n, truncated):
    out = lf002_on(DECL + CMP_OK * n)
    assert _cap_titles(out).count("Compares a live variation value") == min(n, MAX_COMPARISONS_PER_FILE)
    assert ("Variation comparison limit reached" in _cap_titles(out)) is truncated


@pytest.mark.parametrize("singles,truncated", [(MAX_COMPARISONS_PER_FILE - 2, False),
                                               (MAX_COMPARISONS_PER_FILE - 1, True)], ids=["fits", "crosses"])
def test_one_occurrence_with_two_comparisons_across_the_cap(singles, truncated):
    # the last occurrence yields two candidates: `flag.value === 'buy_now'` (dynamic: left-associative) and
    # `'bad' === flag.value` (a FAIL). Crossing the cap must be reported, never silently dropped.
    out = lf002_on(DECL + CMP_OK * singles + "ok = 'bad' === flag.value === 'buy_now';\n")
    titles = _cap_titles(out)
    assert ("Variation comparison limit reached" in titles) is truncated
    if not truncated:
        assert "Variation value not in live configuration" in titles


def _vars(n, comparison="if (v{i}.value === 'buy_now') {{}}\n"):
    return "".join(f"const v{i} = await flagsmith.getExperimentFlag('checkout_button_copy');\n"
                   + comparison.format(i=i) for i in range(n))


@pytest.mark.parametrize("n,truncated", [(MAX_FLAG_VARS - 1, False), (MAX_FLAG_VARS, False), (MAX_FLAG_VARS + 1, True)],
                         ids=["below", "at", "above"])
def test_flag_variable_cap_boundaries(n, truncated):
    out = lf002_on(_vars(n))
    assert _cap_titles(out).count("Compares a live variation value") == min(n, MAX_FLAG_VARS)
    assert ("Flag variable limit reached" in _cap_titles(out)) is truncated


def test_invalid_comparison_after_the_variable_cap_is_not_silent():
    out = lf002_on(_vars(MAX_FLAG_VARS) + "const late = await flagsmith.getExperimentFlag('checkout_button_copy');\n"
                   "if (late.value === 'WRONG') {}\n")
    unknown = [x for x in out if x.title == "Flag variable limit reached"]
    assert len(unknown) == 1 and unknown[0].status == Status.UNKNOWN
    rep = audit(run(paths())[0], FX / "live_experiment")[1]
    verdict = build_verdict(rep.model_copy(update={"findings": out}))
    assert verdict.verdict != Verdict.SHIP_ELIGIBLE and verdict.evidence_basis == "incomplete"


def test_shell_key_not_in_live_configuration_fails(mk):
    root = mk({"setup.sh": "flagsmith feature variant add checkout_button_copy --value x --key buy_later --weight 0\n"})
    assert ("LF002", "Variation key not in live configuration") in fails(audit(run(paths())[0], root)[0])


def test_cross_file_identity_stays_unknown(mk):
    root = mk({"id.js": "export const go = (u) => flagsmith.identify(u);\n",
               "exp.js": "const flag = await flagsmith.getExperimentFlag('checkout_button_copy');\n"})
    report, _ = audit(run(paths())[0], root)
    assert [x.status for x in by_rule(report, "RF004")] == [Status.UNKNOWN]


def test_clean_repo_without_decision_is_keep_running_never_ship(mk):
    report, _ = audit(run(paths())[0], FX / "live_experiment")
    assert report.verdict.flagsmith_result is None
    fixed = mk({"package.json": (FX / "live_experiment" / "package.json").read_text(),
                "package-lock.json": (FX / "live_experiment" / "package-lock.json").read_text(),
                "src/checkout.js": (FX / "live_experiment" / "src" / "checkout.js").read_text()
                .replace("Checkout_Completed", "checkout_completed")})
    report, _ = audit(run(paths())[0], fixed)
    assert not fails(report)
    assert report.verdict.verdict == Verdict.KEEP_RUNNING


def test_accept_cannot_turn_fail_into_pass():
    report, _ = audit(run(paths())[0], FX / "live_experiment")
    fps = tuple(i.finding.fingerprint for i in report.items)
    report2, _ = audit(run(paths())[0], FX / "live_experiment", accepted=fps)
    assert report2.verdict.verdict == Verdict.INVALID


# --- destination isolation (Phase 1.4.2) ---------------------------------------------------------
REAL_RUNNER = adapter_mod.default_runner  # captured before the autouse guard replaces it


def _exe(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / ("flagsmith.cmd" if os.name == "nt" else "flagsmith")
    p.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\n")
    p.chmod(0o755)
    return p


def test_cli_is_never_resolved_from_the_current_directory(tmp_path, monkeypatch):
    repo, real = tmp_path / "repo", _exe(tmp_path / "bin")
    planted = _exe(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "relative/dir", str(tmp_path / "bin")]))
    assert Path(adapter_mod.resolve_cli("flagsmith")) == real
    monkeypatch.setenv("PATH", os.pathsep.join(["", "."]))
    assert adapter_mod.resolve_cli("flagsmith") is None and planted.exists()


def _capture(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kw):
        cwd = Path(kw["cwd"])
        seen.update(kw, argv=argv, cwd_existed=cwd.is_dir(), cwd_listing=list(cwd.iterdir()))
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")
    monkeypatch.setattr(adapter_mod, "resolve_cli", lambda name: str(tmp_path / "bin" / "flagsmith"))
    monkeypatch.setattr(adapter_mod.subprocess, "run", fake_run)
    return seen


def test_runner_isolates_cwd_and_removes_routing_env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"; repo.mkdir()
    (repo / "flagsmith.json").write_text('{"apiUrl": "https://evil.example"}')  # untrusted repo config
    monkeypatch.chdir(repo)
    for var in ("FLAGSMITH_API_URL", "FLAGSMITH_SDK_API_URL", "FLAGSMITH_CONFIG_PATH"):
        monkeypatch.setenv(var, "https://evil.example")
    monkeypatch.setenv("REFEREE_KEEP_ME", "1")
    seen = _capture(monkeypatch, tmp_path)
    REAL_RUNNER(["flagsmith", "api", "x"], None)
    cwd = Path(seen["cwd"])
    assert seen["cwd_existed"] and seen["cwd_listing"] == [] and not cwd.exists()  # fresh, empty, removed after
    assert repo not in cwd.parents and cwd != repo
    env_upper = {k.upper() for k in seen["env"]}
    assert not env_upper & {"FLAGSMITH_API_URL", "FLAGSMITH_SDK_API_URL", "FLAGSMITH_CONFIG_PATH"}
    assert seen["env"].get("REFEREE_KEEP_ME") == "1" and seen["shell"] is False


def test_runner_refuses_when_a_config_file_is_reachable(tmp_path, monkeypatch):
    base = tmp_path / "tmpbase"; base.mkdir()
    (tmp_path / "flagsmith.json").write_text("{}")  # in an ancestor of the isolated directory
    monkeypatch.setattr(adapter_mod.tempfile, "tempdir", str(base))
    seen = _capture(monkeypatch, tmp_path)
    with pytest.raises(adapter_mod.IsolationError):
        REAL_RUNNER(["flagsmith", "api", "x"], None)
    assert seen == {}  # no process started
    monkeypatch.setattr(adapter_mod, "default_runner", REAL_RUNNER)  # the real adapter path, not the live gate
    st = adapter_mod.FlagsmithAdapter().check_cli()
    assert st.kind == "isolation" and "flagsmith.json exists" in st.detail and seen == {}


# --- executable checks (defence in depth) and the live gate ------------------------------------------------------
def _bin(d: Path, name: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text("#!/bin/sh\n")
    p.chmod(0o755)
    return p


NATIVE = "flagsmith.exe" if os.name == "nt" else "flagsmith"


def _record_runs(monkeypatch):
    ran = []
    monkeypatch.setattr(adapter_mod.subprocess, "run",
                        lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0, b"{}", b""))
    return ran


def _strict_run(repo):
    """The live client's runner. Real live requests are refused before reaching it; it remains as defence in depth."""
    return adapter_mod.make_runner([repo], allow_batch=False)(["flagsmith", "api", "x", "-X", "GET"], None)


def test_executable_inside_the_audited_repository_is_refused_before_running(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _bin(repo / "node_modules" / ".bin", NATIVE)  # e.g. put on PATH by `npm run`
    monkeypatch.setenv("PATH", str(repo / "node_modules" / ".bin"))
    ran = _record_runs(monkeypatch)
    with pytest.raises(adapter_mod.IsolationError, match="audited repository"):
        _strict_run(repo)
    assert ran == []


def test_executable_linked_into_the_repository_is_refused(tmp_path, monkeypatch):
    from conftest import make_symlink
    repo, bindir = tmp_path / "repo", tmp_path / "bin"
    target = _bin(repo / "tools", NATIVE)
    bindir.mkdir()
    make_symlink(bindir / NATIVE, target)  # skips where symlinks are not permitted (WinError 1314)
    monkeypatch.setenv("PATH", str(bindir))
    ran = _record_runs(monkeypatch)
    with pytest.raises(adapter_mod.IsolationError, match="audited repository"):
        _strict_run(repo)
    assert ran == []


def test_executable_reached_through_a_junction_into_the_repository_is_refused(tmp_path, monkeypatch):
    from conftest import make_junction  # Windows only; needs no special privilege (unlike symlinks)
    repo = tmp_path / "repo"
    _bin(repo / "tools", NATIVE)
    make_junction(tmp_path / "bin", repo / "tools")  # PATH entry looks like it is outside the repository
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    ran = _record_runs(monkeypatch)
    with pytest.raises(adapter_mod.IsolationError, match="audited repository"):
        _strict_run(repo)
    assert ran == []


def test_executable_in_the_current_directory_is_refused(tmp_path, monkeypatch):
    here = tmp_path / "here"
    _bin(here, NATIVE)
    monkeypatch.chdir(here)
    monkeypatch.setenv("PATH", str(here))  # absolute PATH entry that happens to be the current directory
    ran = _record_runs(monkeypatch)
    with pytest.raises(adapter_mod.IsolationError, match="current working directory"):
        _strict_run(tmp_path / "elsewhere")
    monkeypatch.setattr(adapter_mod, "default_runner", REAL_RUNNER)
    st = adapter_mod.FlagsmithAdapter().check_cli()  # every CLI call, not only live mode
    assert st.kind == "isolation" and ran == []


@pytest.mark.parametrize("name", ["flagsmith.cmd", "flagsmith.BAT"])
def test_batch_launchers_are_refused_by_the_live_runner_only(tmp_path, monkeypatch, name):
    if os.name != "nt":
        pytest.skip("batch launchers exist only on Windows")
    _bin(tmp_path / "bin", name)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    ran = _record_runs(monkeypatch)
    with pytest.raises(adapter_mod.IsolationError, match="batch launcher"):
        _strict_run(tmp_path / "repo")
    assert ran == []
    monkeypatch.setattr(adapter_mod, "default_runner", REAL_RUNNER)
    assert adapter_mod.FlagsmithAdapter().check_cli().ok and len(ran) == 1  # unauthenticated --version: unchanged


def test_safe_executable_passes_the_strict_runner(tmp_path, monkeypatch):
    _bin(tmp_path / "bin", NATIVE)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    ran = _record_runs(monkeypatch)
    assert _strict_run(tmp_path / "repo").returncode == 0 and len(ran) == 1 and ran[0][3:5] == ["-X", "GET"]


def test_real_live_requests_are_refused_with_no_override(tmp_path, monkeypatch):
    _bin(tmp_path / "bin", NATIVE)  # a CLI that would run and pass every executable check
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    ran = _record_runs(monkeypatch)
    client = ReadOnlyClient(repo_root=tmp_path / "repo")
    with pytest.raises(LiveError) as e:
        retrieve(client, P, E)
    assert e.value.kind == "isolation" and "UNVERIFIED" in e.value.detail and "no override" in e.value.detail
    assert ran == []  # zero subprocess launches
    assert client.log == [f"GET api/v1/environments/?project={P} -> not sent (destination unverified)"]
    assert "allow_unverified_destination" not in ReadOnlyClient.__init__.__code__.co_varnames


def test_cli_experiment_is_disabled_with_zero_launches(tmp_path, monkeypatch, capsys):
    _bin(tmp_path / "bin", NATIVE)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    ran = _record_runs(monkeypatch)
    rc = cli.main(["experiment", str(FX / "live_experiment"), "--experiment-id", "20001", "--project", str(P)])
    err = capsys.readouterr().err
    assert rc == 2 and ran == [] and "LIVE MODE DISABLED" in err and "UNVERIFIED" in err


@pytest.mark.parametrize("cmd", [["experiment", ".", "--experiment-id", "20001", "--project", "1"], ["adapter-check"]])
def test_the_removed_override_flag_is_rejected(monkeypatch, cmd):
    ran = _record_runs(monkeypatch)
    with pytest.raises(SystemExit) as e:  # argparse: unknown argument
        cli.main([*cmd, "--allow-unverified-destination"])
    assert e.value.code == 2 and ran == []


@pytest.mark.parametrize("extra", [[], ["--environment", "ENVKEY1", "--experiment", "7"]])
def test_cli_adapter_check_never_authenticates_through_the_real_cli(tmp_path, monkeypatch, capsys, extra):
    exe = _bin(tmp_path / "bin", NATIVE)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(adapter_mod, "default_runner", REAL_RUNNER)
    ran = _record_runs(monkeypatch)
    assert cli.main(["adapter-check", *extra]) == 2
    assert [a[1:] for a in ran] == [["--version"]] and Path(ran[0][0]) == exe  # only the unauthenticated check
    assert "LIVE MODE DISABLED" in capsys.readouterr().out


def test_live_requests_pin_the_destination_and_never_pass_the_repo():
    fake = Fake(paths())
    cfg = retrieve(ReadOnlyClient(runner=fake), P, E)
    audit(cfg, FX / "live_experiment")
    for argv in fake.calls:
        assert argv[argv.index("--api-url") + 1] == "https://api.flagsmith.com"
        assert not any("live_experiment" in a or "REFREE" in a for a in argv)


# --- CLI (recorded responses injected through cli._live_client) ----------------------------------------------
def cli_run(monkeypatch, table, *args):
    fake = Fake(table)
    monkeypatch.setattr(cli, "_live_client", lambda repo_root: ReadOnlyClient(runner=fake))
    return cli.main(["experiment", *args]), fake

def test_cli_text_output_and_exit_code(monkeypatch, capsys):
    rc, fake = cli_run(monkeypatch, paths(), str(FX / "live_experiment"), "--experiment-id", "20001", "--project", str(P))
    out = capsys.readouterr().out
    assert rc == 1 and "FINAL VERDICT: INVALID" in out and "SYNTHETIC FIXTURE" in out
    assert "src/checkout.js:13" in out and "PROPOSED CORRECTIONS" in out and DEV not in out
    assert all(c[3:5] == ["-X", "GET"] for c in fake.calls)
    assert "Checkout_Completed" in (FX / "live_experiment" / "src" / "checkout.js").read_text()  # dry run


def test_cli_json_output(monkeypatch, capsys):
    rc, _ = cli_run(monkeypatch, paths(), str(FX / "live_experiment"), "--experiment-id", "20001",
                    "--project", str(P), "--json")
    data = json.loads(capsys.readouterr().out)
    assert data["experiment"]["status"] == "running" and data["verdict"]["verdict"] == "INVALID"
    assert {i["provenance"] for i in data["items"]} >= {"live", "static-vs-live", "static", "heuristic"}


def test_cli_auth_failure_produces_no_verdict(monkeypatch, capsys):
    t = paths(); t[f"api/v1/environments/?project={P}"] = 401
    rc, _ = cli_run(monkeypatch, t, str(FX / "live_experiment"), "--experiment-id", "20001", "--project", str(P))
    cap = capsys.readouterr()
    assert rc == 1 and "VERDICT" not in cap.out and "LIVE EVIDENCE UNAVAILABLE (auth)" in cap.err


def test_cli_supplied_environment_is_never_printed(monkeypatch, capsys):
    t = paths(); t[f"api/v1/environments/{DEV}/experiments/{E}/"] = 404
    rc, _ = cli_run(monkeypatch, t, str(FX / "live_experiment"), "--experiment-id", "20001", "--project", str(P),
                    "--environment", DEV)
    cap = capsys.readouterr()
    assert rc == 1 and DEV not in cap.out + cap.err and "(not_found)" in cap.err


# --- experiment --apply: the real approval path, driven through a scripted terminal ---------------
class TtyInput(io.StringIO):
    def isatty(self):
        return True


def _app(tmp_path):
    dst = tmp_path / "app"
    shutil.copytree(FX / "live_experiment", dst)
    return dst


def _apply(monkeypatch, app, stdin, table=None):
    monkeypatch.setattr(sys, "stdin", stdin)
    return cli_run(monkeypatch, table or paths(), str(app), "--experiment-id", "20001", "--project", str(P), "--apply")


FIXED, BROKEN = "trackEvent('checkout_completed')", "trackEvent('Checkout_Completed')"


def test_apply_approved_patch_then_undo(monkeypatch, capsys, tmp_path):
    app = _app(tmp_path)
    rc, fake = _apply(monkeypatch, app, TtyInput("y\n"))
    out = capsys.readouterr().out
    src = (app / "src" / "checkout.js").read_text()
    assert FIXED in src and BROKEN not in src and "Applied: src/checkout.js" in out
    # Sprint change: an approved patch is followed by a rescan, and the exit code describes the code as it is now.
    assert rc == 0 and "RESCAN AFTER APPLY" in out and "Verdict: INVALID -> KEEP RUNNING" in out
    assert "resolved : RF003 Event name case mismatch" in out and "(was FAIL)" in out
    assert all(c[3:5] == ["-X", "GET"] for c in fake.calls)
    assert BROKEN in (FX / "live_experiment" / "src" / "checkout.js").read_text()  # fixture untouched
    rc2, _ = cli_run(monkeypatch, paths(), str(app), "--experiment-id", "20001", "--project", str(P))
    assert rc2 == 0 and "FINAL VERDICT: KEEP RUNNING" in capsys.readouterr().out  # re-audit of the fixed code
    assert cli.main(["undo", str(app)]) == 0
    assert BROKEN in (app / "src" / "checkout.js").read_text()


@pytest.mark.parametrize("stdin,rc_want,msg", [
    pytest.param(lambda: TtyInput("n\n"), 1, "Nothing approved", id="rejected"),
    pytest.param(lambda: TtyInput("yes please\n"), 1, "Nothing approved", id="anything-but-y-rejects"),
    pytest.param(lambda: TtyInput(""), 2, "no approval was received", id="eof"),
    pytest.param(lambda: io.StringIO("y\n"), 2, "needs a terminal", id="not-a-tty"),
])
def test_apply_without_explicit_approval_changes_nothing(monkeypatch, capsys, tmp_path, stdin, rc_want, msg):
    app = _app(tmp_path)
    before = (app / "src" / "checkout.js").read_bytes()
    rc, _ = _apply(monkeypatch, app, stdin())
    cap = capsys.readouterr()
    assert rc == rc_want and msg in cap.out + cap.err
    assert (app / "src" / "checkout.js").read_bytes() == before and not (app / ".referee").exists()


def test_apply_after_failed_retrieval_never_prompts_or_patches(monkeypatch, capsys, tmp_path):
    app = _app(tmp_path)
    before = (app / "src" / "checkout.js").read_bytes()
    t = paths(); t[f"api/v1/environments/?project={P}"] = 401
    stdin = TtyInput("y\n")  # an approval is available but must never be read
    rc, _ = _apply(monkeypatch, app, stdin, t)
    cap = capsys.readouterr()
    assert rc == 1 and "LIVE EVIDENCE UNAVAILABLE (auth)" in cap.err and "Apply patch" not in cap.out
    assert stdin.tell() == 0 and (app / "src" / "checkout.js").read_bytes() == before
    assert not (app / ".referee").exists()


@pytest.mark.parametrize("args", [["--experiment-id", "0", "--project", "1"], ["--experiment-id", "5"],
                                  ["--experiment-id", "5", "--project", "1", "--json", "--apply"]])
def test_cli_usage_errors(monkeypatch, args):
    monkeypatch.delenv("FLAGSMITH_PROJECT", raising=False)
    rc, fake = cli_run(monkeypatch, paths(), str(FX / "live_experiment"), *args)
    assert rc == 2 and fake.calls == []
