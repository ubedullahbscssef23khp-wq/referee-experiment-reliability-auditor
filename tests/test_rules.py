import json
from referee.models import Status as S
from referee.scanner import scan, split_args, literal, parse_ver
from conftest import statuses

PKG = lambda deps: json.dumps({"dependencies": deps})


# ---- helpers ----
def test_split_args_nested_and_quotes():
    args, _ = split_args("'a, b', fn(x, y), `t${z}`)", 0)
    assert args == ["'a, b'", "fn(x, y)", "`t${z}`"]

def test_literal_and_version():
    assert literal("'x'") == "x" and literal("`a${b}`") is None and literal("name") is None
    assert parse_ver("^12.4.0") == (12, 4, 0) and parse_ver("latest") is None


# ---- RF001 ----
def test_rf001_declared_range_alone_is_only_a_low_warning(mk):
    r = scan(mk({"package.json": PKG({"@flagsmith/flagsmith": "^12.4.0"})}))
    fd = [x for x in r.findings if x.rule_id == "RF001"][0]
    assert fd.status == S.WARNING and fd.severity.value == "low" and "unverified" in fd.explanation

def test_rf001_exact_pin_too_old_fails(mk):
    assert statuses(scan(mk({"package.json": PKG({"@flagsmith/flagsmith": "12.3.0"})})), "RF001") == [S.FAIL]

def test_rf001_range_permitting_old_versions_warns_medium(mk):
    fd = [x for x in scan(mk({"package.json": PKG({"@flagsmith/flagsmith": "^12.3.0"})})).findings if x.rule_id == "RF001"][0]
    assert fd.status == S.WARNING and fd.severity.value == "medium"

def test_rf001_legacy_node(mk):
    assert S.FAIL in statuses(scan(mk({"package.json": PKG({"flagsmith-nodejs": "^3.0.0"})})), "RF001")

def test_rf001_python_pinned_and_old(mk):
    assert S.PASS in statuses(scan(mk({"requirements.txt": "flagsmith==6.3.0\n"})), "RF001")

def test_rf001_python_old(mk):
    assert S.FAIL in statuses(scan(mk({"requirements.txt": "flagsmith==6.1.0\n"})), "RF001")

def test_rf001_unknown_without_sdk(mk):
    assert statuses(scan(mk({"package.json": PKG({"react": "18"})})), "RF001") == [S.UNKNOWN]


# ---- RF002 ----
def test_rf002_missing_key_with_continuation(mk):
    r = scan(mk({"s.sh": 'flagsmith feature variant add f \\\n  --value "Big Blue" \\\n  --weight 0\n'}))
    fd = [x for x in r.findings if x.rule_id == "RF002"][0]
    assert fd.status == S.FAIL and fd.line == 1 and fd.meta["key"] == "big_blue" and fd.fixable

def test_rf002_has_key(mk):
    assert statuses(scan(mk({"s.sh": "flagsmith feature variant add f --value a --key a --weight 0\n"})), "RF002") == [S.PASS]

def test_rf002_variants_flag_warns(mk):
    assert S.WARNING in statuses(scan(mk({"s.sh": "flagsmith feature create f --variants a,b\n"})), "RF002")

def test_rf002_unknown_when_no_commands(mk):
    assert statuses(scan(mk({"a.js": "1"})), "RF002") == [S.UNKNOWN]


# ---- RF003 ----
JS = "flagsmith.getExperimentFlag('f');\n{}\n"

def test_rf003_exact_match(mk):
    r = scan(mk({"a.js": JS.format("flagsmith.trackEvent('purchase');")}), ["purchase"])
    assert statuses(r, "RF003") == [S.PASS]

def test_rf003_case_mismatch_fixable(mk):
    r = scan(mk({"a.js": JS.format("flagsmith.trackEvent('Purchase');")}), ["purchase"])
    fd = [x for x in r.findings if x.rule_id == "RF003"][0]
    assert fd.status == S.FAIL and fd.fixable and fd.meta["new"] == "purchase"

def test_rf003_reserved_prefix(mk):
    r = scan(mk({"a.js": JS.format("flagsmith.trackEvent('$flag_exposure');")}), ["x"])
    assert S.FAIL in statuses(r, "RF003")

def test_rf003_unknown_without_metric(mk):
    r = scan(mk({"a.js": JS.format("flagsmith.trackEvent('p');")}))
    assert S.UNKNOWN in statuses(r, "RF003")

def test_rf003_metric_never_tracked(mk):
    r = scan(mk({"a.js": JS.format("flagsmith.trackEvent('other');")}), ["purchase"])
    assert S.FAIL in statuses(r, "RF003")

def test_rf003_dynamic_name_unknown(mk):
    r = scan(mk({"a.js": JS.format("flagsmith.trackEvent(name);")}), ["p"])
    assert S.UNKNOWN in statuses(r, "RF003")
    # RF003 review (G1): the unresolved name could be 'p', so 'p' is "not established" (UNKNOWN), never a FAIL
    assert S.FAIL not in statuses(r, "RF003")
    assert {x.title for x in r.findings if x.rule_id == "RF003"} == {"Dynamic event name", "Metric event not established"}

def test_rf003_no_track_but_experiment_warns(mk):
    assert statuses(scan(mk({"a.js": "flagsmith.getExperimentFlag('f');"})), "RF003") == [S.WARNING]


# ---- RF004 ----
def test_rf004_ok_order(mk):
    r = scan(mk({"a.js": "flagsmith.identify(u);\nflagsmith.getExperimentFlag('f');"}))
    assert statuses(r, "RF004") == [S.PASS]

def test_rf004_identify_after(mk):
    r = scan(mk({"a.js": "flagsmith.getExperimentFlag('f');\nflagsmith.identify(u);"}))
    assert statuses(r, "RF004") == [S.WARNING]

def test_rf004_never_identified(mk):
    assert statuses(scan(mk({"a.js": "flagsmith.getExperimentFlag('f');"})), "RF004") == [S.FAIL]

def test_rf004_identify_in_other_file_unknown(mk):
    r = scan(mk({"a.js": "flagsmith.getExperimentFlag('f');", "b.js": "flagsmith.identify(u);"}))
    assert statuses(r, "RF004") == [S.UNKNOWN]

def test_rf004_node_needs_identity_arg(mk):
    r = scan(mk({"a.js": "require('@flagsmith/nodejs');\nawait fs.getExperimentFlag('f');"}))
    assert statuses(r, "RF004") == [S.FAIL]

def test_rf004_node_with_identity(mk):
    r = scan(mk({"a.js": "require('@flagsmith/nodejs');\nawait fs.getExperimentFlag('f', uid);"}))
    assert statuses(r, "RF004") == [S.PASS]


# ---- RF005 ----
def test_rf005_random_node_identity(mk):
    r = scan(mk({"a.js": "require('@flagsmith/nodejs');\nfs.getExperimentFlag('f', crypto.randomUUID());"}))
    assert S.FAIL in statuses(r, "RF005")

def test_rf005_identify_generated_warns(mk):
    assert S.WARNING in statuses(scan(mk({"a.js": "flagsmith.identify(crypto.randomUUID());"})), "RF005")

def test_rf005_stable_pass(mk):
    r = scan(mk({"a.js": "flagsmith.identify(`user_${i}`);"}))
    assert statuses(r, "RF005") == [S.PASS]


# ---- RF006 ----
def test_rf006_top_level_commonjs_fails_but_is_recommendation_only(mk):
    r = scan(mk({"scripts/a.js": "flagsmith.trackEvent('x');\nprocess.exit(0);\n"}))
    fd = [x for x in r.findings if x.rule_id == "RF006"][0]
    assert fd.status == S.FAIL and not fd.fixable and "top-level await" in fd.remediation

def test_rf006_flush_passes(mk):
    r = scan(mk({"scripts/a.js": "flagsmith.trackEvent('x');\nawait flagsmith.flushEvents();\nprocess.exit(0);"}))
    assert statuses(r, "RF006") == [S.PASS]

def test_rf006_app_without_flush_warns(mk):
    assert statuses(scan(mk({"src/a.js": "flagsmith.trackEvent('x');"})), "RF006") == [S.WARNING]

def test_rf006_ignores_node_modules(mk):
    r = scan(mk({"node_modules/x/a.js": "flagsmith.trackEvent('x');process.exit(0)"}))
    assert statuses(r, "RF006") == [S.UNKNOWN]
