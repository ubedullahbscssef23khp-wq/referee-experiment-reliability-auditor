"""Live Flagsmith experiment audit (Phase 1.4). READ-ONLY.

Every request goes through `ReadOnlyClient.request`, which:
  * refuses any method other than GET (and always passes `-X GET` explicitly to `flagsmith api`;
    the CLI implies POST only when -F/-f/--input are given, and those are never passed);
  * refuses any path that is not built from the explicit endpoint allow-list below;
  * never retries; classifies 401/403/404/429/5xx, timeouts, invalid JSON and oversized bodies.

Endpoints and response fields come from Flagsmith's official OpenAPI schema
(https://api.flagsmith.com/api/v1/swagger.json, OpenAPI 3.1) and were confirmed against a live read.
The results endpoint's schema documents no statistics or decision fields, so no decision is extracted:
a live audit never yields SHIP-ELIGIBLE on its own.

The environment key is held in memory only: it is never stored in a report, and every message that
could contain it is passed through the adapter's redaction with the key as a known secret.
"""
from __future__ import annotations

import json
import re
import string
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict, ValidationError

from . import adapter as adapter_mod
from .adapter import FlagsmithAdapter, Runner, sanitize_text
from .models import Finding, ScanReport, Severity, Status, VerdictReport
from .scanner import (AMBIGUOUS, CODE, COMMENT, STRING, TEMPLATE, Context, LexMap, Source, f, find_calls,
                      literal, logical_lines, scan)
from .verdict import build_verdict

MAX_RESPONSE_BYTES = 2_000_000
MAX_ENV_PAGES = 5
MAX_ENVIRONMENTS = 50
MAX_METRICS = 20
MAX_REQUESTS = 80             # per audit (one client); also covers pagination and environment search
TIME_BUDGET_SECONDS = 300.0   # checked before each request; worst case adds one request's timeout (adapter: 60 s)

# --- endpoint allow-list ----------------------------------------------------------------------
ENDPOINTS: dict[str, str] = {
    "environments": "api/v1/environments/?project={project}",
    "environments_page": "api/v1/environments/?page={page}&project={project}",
    "experiment": "api/v1/environments/{env}/experiments/{experiment}/",
    "metric": "api/v1/environments/{env}/experiment-metrics/{metric}/",
    "warehouses": "api/v1/environments/{env}/warehouse-connections/",
    "feature": "api/v1/projects/{project}/features/{feature}/",
}
_PARAM_RE = {"env": re.compile(r"[A-Za-z0-9_\-]{1,128}")}
_INT_RE = re.compile(r"[0-9]{1,18}")
_ALLOWED_PATHS = [re.compile(re.escape(t).replace(r"\{env\}", r"[A-Za-z0-9_\-]{1,128}")
                             .replace(r"\{project\}", "[0-9]{1,18}").replace(r"\{experiment\}", "[0-9]{1,18}")
                             .replace(r"\{metric\}", "[0-9]{1,18}").replace(r"\{feature\}", "[0-9]{1,18}")
                             .replace(r"\{page\}", "[0-9]{1,4}")) for t in ENDPOINTS.values()]
_FORBIDDEN_ARGS = {"-F", "--field", "-f", "--raw-field", "--input", "-H", "--header", "--sdk"}
# The only destination: Flagsmith SaaS (the host verified in Phase 1.4). Passed explicitly on every request, while the
# runner removes every repository-reachable source of another host (see adapter.default_runner).
API_URL = "https://api.flagsmith.com"
# Not established offline (Phase 1.4.2 review): how the installed CLI resolves its API URL (flag vs. environment vs.
# user-level settings), whether it follows redirects with credentials, and where a successful response came from
# (it prints no URL). Real CLI requests are therefore refused unconditionally while this is unverified.
DESTINATION_UNVERIFIED = ("API destination isolation is UNVERIFIED (CLI URL precedence, user-level settings and "
                          "redirect handling cannot be checked offline), so live authenticated requests are disabled. "
                          "There is no override: no operator flag can verify the destination.")
# The URL is captured broadly and judged by the trust policy below (Phase 1.6, P16-A1): the previous host-only pattern
# did not match URLs with credentials, IPv6 literals or upper-case schemes, so such off-policy destinations were
# reported as a generic "error" instead of "isolation".
_CLI_STATUS_RE = re.compile(r"Error: ([A-Z]{3,7}) (\S{1,4096}) returned ([1-5][0-9]{2})(?: [^\r\n]{0,200})?")
# API destination trust policy (Phase 1.6): https, exactly this host (case-insensitive; no IP literals, no trailing dot,
# no IDN/percent-encoded look-alikes), default port only, no credentials in the URL.
APPROVED_API_HOST = "api.flagsmith.com"
APPROVED_API_PORT = 443

ErrorKind = Literal["auth", "permission", "not_found", "rate_limited", "server_error", "http_error", "timeout",
                    "invalid_json", "too_large", "schema", "forbidden_operation", "cli_unavailable",
                    "unsafe_argument", "isolation", "limit", "error"]


class LiveError(Exception):
    def __init__(self, kind: ErrorKind, detail: str) -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail = kind, detail


def _destination_problem(url: object, base_only: bool) -> Optional[str]:
    """Why `url` is not the approved Flagsmith API destination, or None. With base_only, no path/query is allowed
    (the --api-url REFEREE passes); otherwise a request path and query are allowed (a URL the CLI reports).
    The reason never quotes the URL, which could carry credentials."""
    if not isinstance(url, str) or not url or len(url) > 4096:
        return "malformed URL"
    if any(c.isspace() or ord(c) < 32 or c == "\\" for c in url):
        return "whitespace, control characters or backslashes in the URL"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "malformed URL"
    if parts.scheme != "https":
        return "scheme is not https"
    if parts.username is not None or parts.password is not None:
        return "credentials embedded in the URL"
    if parts.hostname != APPROVED_API_HOST:
        return "host is not the approved Flagsmith API host"
    if port not in (None, APPROVED_API_PORT):
        return f"port {port} is not {APPROVED_API_PORT}"
    if parts.fragment or (base_only and (parts.path not in ("", "/") or parts.query)):
        return "unexpected path, query or fragment"
    return None


def check_api_destination(url: str, *, base_only: bool) -> None:
    """Raise LiveError('isolation') unless `url` satisfies the API destination trust policy."""
    problem = _destination_problem(url, base_only)
    if problem:
        raise LiveError("isolation", f"unexpected API destination: {problem}")


def _classify(adapter_kind: str, detail: str) -> ErrorKind:
    if adapter_kind == "timeout":
        return "timeout"
    if adapter_kind in ("not_found", "os_error"):  # the adapter's not_found means the CLI binary is missing
        return "cli_unavailable"
    if adapter_kind in ("unsafe_argument", "isolation"):
        return adapter_kind  # type: ignore[return-value]
    status = cli_status_line(detail)
    if status is None:
        return "error"  # no structured status: never guessed from response-body text
    method, url, code = status
    if method != "GET" or _destination_problem(url, base_only=False):
        return "isolation"  # the CLI reports another method or a destination outside the trust policy
    return {401: "auth", 403: "permission", 404: "not_found", 429: "rate_limited"}.get(
        code, "server_error" if code >= 500 else "http_error")


def cli_status_line(detail: str) -> Optional[tuple[str, str, int]]:
    """(method, url, status) from the CLI's own result line `Error: GET <url> returned <NNN> ...`.
    The CLI prints the response body first and this line after it, so the LAST full-line match is the CLI's;
    a body cannot override it by containing similar text."""
    found = None
    for ln in detail.splitlines():
        m = _CLI_STATUS_RE.fullmatch(ln.strip())
        if m:
            found = (m.group(1), m.group(2), int(m.group(3)))
    return found


def _short(detail: str) -> str:
    lines = [ln.strip() for ln in detail.splitlines() if ln.strip()]
    status = [ln for ln in lines if _CLI_STATUS_RE.fullmatch(ln)]
    pick = status[-1] if status else (lines[0] if lines else "no detail")
    return pick[:300]


class ReadOnlyClient:
    """GET-only access to an explicit allow-list of Flagsmith Admin API endpoints, via `flagsmith api`."""

    def __init__(self, runner: Optional[Runner] = None, binary: str = "flagsmith",
                 clock: Callable[[], float] = time.monotonic, repo_root: Optional[Path] = None) -> None:
        # With no injected runner this client would run the real, authenticated CLI. API destination isolation is
        # UNVERIFIED (see DESTINATION_UNVERIFIED), so every such request is refused before any process starts. The
        # stricter runner (adapter.check_executable: not in the audited repository or the current directory, not a
        # .cmd/.bat launcher) stays in place as defence in depth. An injected runner (tests, recorded responses) is
        # the caller's responsibility.
        self.real_cli = runner is None
        if runner is None:
            runner = adapter_mod.make_runner([repo_root] if repo_root is not None else [], allow_batch=False)
        self.adapter = FlagsmithAdapter(runner, binary)
        self.secrets: set[str] = set()
        self.log: list[str] = []  # "GET <path with <environment> placeholder> -> outcome"
        self.clock = clock
        self.deadline = clock() + TIME_BUDGET_SECONDS
        self.requests = 0

    def get(self, endpoint: str, **params: str | int) -> Any:
        return self.request("GET", endpoint, **params)

    def request(self, method: str, endpoint: str, **params: str | int) -> Any:
        if method != "GET":
            raise LiveError("forbidden_operation", f"refusing {method!r}: the live integration is GET-only")
        template = ENDPOINTS.get(endpoint)
        if template is None:
            raise LiveError("forbidden_operation", f"endpoint {endpoint!r} is not on the allow-list")
        required = {name for _, name, _, _ in string.Formatter().parse(template) if name}
        if set(params) != required:
            raise LiveError("forbidden_operation", f"endpoint {endpoint!r} takes exactly the parameters "
                                                   f"{sorted(required)}, got {sorted(params)}")
        clean: dict[str, str] = {}
        for k, v in params.items():
            s = str(v)
            if not (_PARAM_RE.get(k) or _INT_RE).fullmatch(s):
                raise LiveError("forbidden_operation", f"parameter {k!r} has an unexpected format")
            clean[k] = s
        path = template.format(**clean)
        if not any(r.fullmatch(path) for r in _ALLOWED_PATHS):
            raise LiveError("forbidden_operation", "built path is not on the allow-list")
        if "env" in clean:
            self.secrets.add(clean["env"])
        shown = template.format(**{**clean, "env": "<environment>"})
        check_api_destination(API_URL, base_only=True)  # fails closed if the pinned destination was ever altered
        argv = ["api", path, "-X", "GET", "--api-url", API_URL, "--no-input"]
        if _FORBIDDEN_ARGS.intersection(argv) or argv[2:4] != ["-X", "GET"]:  # not an assert: survives python -O
            raise LiveError("forbidden_operation", "request arguments are not a plain GET")
        if self.real_cli:  # no override exists
            self.log.append(f"GET {shown} -> not sent (destination unverified)")
            raise LiveError("isolation", DESTINATION_UNVERIFIED)
        if self.requests >= MAX_REQUESTS:
            self.log.append(f"GET {shown} -> not sent (request limit)")
            raise LiveError("limit", f"request limit of {MAX_REQUESTS} reached")
        if self.clock() >= self.deadline:
            self.log.append(f"GET {shown} -> not sent (time budget)")
            raise LiveError("limit", f"time budget of {TIME_BUDGET_SECONDS:g}s exhausted")
        self.requests += 1
        st, raw = self.adapter._run(argv, known_secrets=self.secrets)
        if not st.ok:
            kind = _classify(st.kind, st.detail)
            self.log.append(f"GET {shown} -> {kind}")
            raise LiveError(kind, sanitize_text(_short(st.detail), self.secrets))
        if len(raw.encode("utf-8")) > MAX_RESPONSE_BYTES:
            self.log.append(f"GET {shown} -> too_large")
            raise LiveError("too_large", f"response exceeds {MAX_RESPONSE_BYTES} bytes")
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):  # JSONDecodeError, int-digit limit, nesting too deep: all fail closed
            self.log.append(f"GET {shown} -> invalid_json")
            raise LiveError("invalid_json", f"GET {shown} did not return usable JSON") from None
        self.log.append(f"GET {shown} -> 200")
        return data


# --- validated models (fields from the official OpenAPI schema) ---------------------------------
class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class Environment(_Strict):
    id: int
    name: str
    api_key: str
    project: int


class ExperimentFeatureRef(_Strict):
    id: int
    name: str


class ExperimentMetricRef(_Strict):
    metric: int
    metric_name: str


class Experiment(_Strict):
    id: int
    name: str
    status: Literal["created", "running", "paused", "completed"]
    feature: ExperimentFeatureRef
    metrics: list[ExperimentMetricRef]
    experiment_rollout: Optional[dict[str, Any]] = None
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    rollout_decision: Optional[str] = None


class Variation(_Strict):
    id: int
    key: Optional[str]  # required field, nullable: a null key is a configuration defect, not a schema error
    type: Optional[str] = None
    string_value: Optional[str] = None
    integer_value: Optional[int] = None
    boolean_value: Optional[bool] = None
    default_percentage_allocation: float

    @property
    def value(self) -> Optional[str]:
        """The value the SDK returns for this variation (never its key or id)."""
        if self.string_value is not None:
            return self.string_value
        if self.integer_value is not None:
            return str(self.integer_value)
        if self.boolean_value is not None:
            return "true" if self.boolean_value else "false"
        return None


class Feature(_Strict):
    id: int
    name: str
    type: str
    project: int
    default_enabled: bool
    initial_value: Optional[str]
    multivariate_options: list[Variation]


class MetricExperimentRef(_Strict):
    id: int
    name: str
    status: str


class Metric(_Strict):
    id: int
    name: str
    aggregation: str
    direction: str
    definition: Any
    experiments: list[MetricExperimentRef]

    @property
    def event(self) -> Optional[str]:
        """`definition` is untyped in the schema; the documented shape is {"version": 1, "event": "<event>"}."""
        d = self.definition
        ev = d.get("event") if isinstance(d, dict) else None
        return ev if isinstance(ev, str) and ev else None


class Warehouse(_Strict):  # `config` and write-only `credentials` are deliberately not modelled (never retained)
    id: int
    warehouse_type: str
    status: str
    total_events_received: Optional[int] = None


class RolloutValue(_Strict):
    multivariate_feature_option: int
    percentage_allocation: float


class Rollout(_Strict):
    enabled: bool
    rollout_percentage: float
    multivariate_feature_state_values: list[RolloutValue]


def _parse(model: type[BaseModel], data: Any, what: str) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError as e:
        errs = "; ".join(f"{'.'.join(map(str, x['loc'])) or '<root>'}: {x['msg']}" for x in e.errors()[:5])
        raise LiveError("schema", f"{what} response does not match the documented schema ({errs})") from None
    except RecursionError:
        raise LiveError("schema", f"{what} response is nested too deeply") from None


@dataclass
class LiveConfig:
    project_id: int
    environment_id: Optional[int]
    environment_name: str
    experiment: Experiment
    feature: Feature
    metrics: list[Metric]
    warehouses: Optional[list[Warehouse]]
    warehouse_error: Optional[str] = None
    requests: list[str] = field(default_factory=list)
    source: Literal["live", "snapshot"] = "live"   # "snapshot": read from files captured with the Flagsmith CLI
    snapshot_info: dict[str, Any] = field(default_factory=dict)


def _find_experiment(client: ReadOnlyClient, project_id: int, experiment_id: int
                     ) -> tuple[Optional[Environment], str, Experiment]:
    envs: list[Environment] = []
    for page in range(1, MAX_ENV_PAGES + 1):
        data = (client.get("environments", project=project_id) if page == 1
                else client.get("environments_page", project=project_id, page=page))
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise LiveError("schema", "environment list is not a paginated object")
        for item in data["results"]:
            env = _parse(Environment, item, "environment")
            client.secrets.add(env.api_key)
            if env.project != project_id:
                raise LiveError("schema", f"environment {env.id} belongs to project {env.project}, not {project_id}")
            envs.append(env)
        if not data.get("next") or len(envs) >= MAX_ENVIRONMENTS:
            break
    for env in envs[:MAX_ENVIRONMENTS]:
        try:
            raw = client.get("experiment", env=env.api_key, experiment=experiment_id)
        except LiveError as e:
            if e.kind == "not_found":
                continue
            raise
        return env, env.name, _parse(Experiment, raw, "experiment")
    raise LiveError("not_found", f"experiment {experiment_id} was not found in the {len(envs[:MAX_ENVIRONMENTS])} "
                                 f"environment(s) of project {project_id} that were searched")


def retrieve(client: ReadOnlyClient, project_id: int, experiment_id: int,
             environment_key: Optional[str] = None) -> LiveConfig:
    """Read experiment, feature, metrics and warehouse status. Raises LiveError if core evidence is unavailable."""
    if environment_key:
        if not _PARAM_RE["env"].fullmatch(environment_key):
            raise LiveError("forbidden_operation", "environment key has an unexpected format")
        client.secrets.add(environment_key)
        env_key, env_id, env_name = environment_key, None, "(supplied with --environment)"
        exp = _parse(Experiment, client.get("experiment", env=env_key, experiment=experiment_id), "experiment")
    else:
        env, env_name, exp = _find_experiment(client, project_id, experiment_id)
        env_key, env_id = env.api_key, env.id
    if exp.id != experiment_id:
        raise LiveError("schema", f"requested experiment {experiment_id} but the API returned {exp.id}")
    feature = _parse(Feature, client.get("feature", project=project_id, feature=exp.feature.id), "feature")
    if feature.id != exp.feature.id:
        raise LiveError("schema", f"feature id mismatch: experiment uses {exp.feature.id}, API returned {feature.id}")
    if feature.project != project_id:
        raise LiveError("schema", f"feature {feature.id} belongs to project {feature.project}, not {project_id}")
    if len(exp.metrics) > MAX_METRICS:
        raise LiveError("limit", f"experiment has {len(exp.metrics)} metrics; at most {MAX_METRICS} are read")
    metrics: list[Metric] = []
    for ref in exp.metrics:
        m = _parse(Metric, client.get("metric", env=env_key, metric=ref.metric), "metric")
        if m.id != ref.metric:
            raise LiveError("schema", f"metric id mismatch: experiment references {ref.metric}, API returned {m.id}")
        metrics.append(m)
    warehouses: Optional[list[Warehouse]] = None
    werr: Optional[str] = None
    try:
        raw = client.get("warehouses", env=env_key)
        if not isinstance(raw, list):
            raise LiveError("schema", "warehouse-connections response is not a list")
        warehouses = [_parse(Warehouse, w, "warehouse connection") for w in raw]
    except LiveError as e:
        if e.kind in ("auth", "cli_unavailable", "unsafe_argument", "isolation", "limit"):
            raise
        werr = f"{e.kind}: {e.detail}"
    return LiveConfig(project_id, env_id, env_name, exp, feature, metrics, warehouses, werr, client.log)


# --- configuration audit (provenance: live) -----------------------------------------------------
def audit_config(cfg: LiveConfig) -> list[Finding]:
    out: list[Finding] = []
    exp, feat = cfg.experiment, cfg.feature
    H, I = Severity.HIGH, Severity.INFO
    opts = feat.multivariate_options
    if exp.feature.name != feat.name:
        out.append(f("LF100", "Feature name mismatch", Status.FAIL, H,
                     f"Experiment {exp.id} names feature '{exp.feature.name}' but feature {feat.id} is '{feat.name}'.",
                     "Re-check the experiment in the Flagsmith dashboard."))
    if not opts:
        out.append(f("LF101", "Experiment flag has no variations", Status.FAIL, H,
                     f"Feature '{feat.name}' (type {feat.type or 'blank'}) has no multivariate options, so there is nothing to compare.",
                     f"Add a variation: flagsmith feature variant add {feat.name} --value <v> --key <k> --weight 0."))
    keyless = [o for o in opts if not o.key]
    for o in keyless:
        out.append(f("LF102", "Live variation has no key", Status.FAIL, H,
                     f"Variation id {o.id} (value {o.value!r}) has no key. Exposures are attributed by label, so it records none.",
                     "Recreate the variation with --key (keys are read-only once created)."))
    keys = [o.key for o in opts if o.key]
    dups = sorted({k for k in keys if keys.count(k) > 1})
    if dups:
        out.append(f("LF103", "Duplicate variation keys", Status.FAIL, H,
                     f"Key(s) {', '.join(dups)} are used by more than one variation; exposures cannot be told apart.",
                     "Give every variation a unique key."))
    if opts and not keyless and not dups:
        out.append(f("LF103", "Live variation keys", Status.PASS, I,
                     "Verified live: " + ", ".join(f"key '{o.key}' (id {o.id}, value {o.value!r})" for o in opts)
                     + f"; control value {feat.initial_value!r}. (Answers RF002's request to check keys in Flagsmith.)",
                     "None"))
    rollout = exp.experiment_rollout
    try:
        ro = Rollout.model_validate(rollout) if rollout is not None else None
    except ValidationError:
        ro = None
    if ro is None:
        out.append(f("LF104", "Experiment rollout", Status.UNKNOWN, Severity.MEDIUM,
                     "The experiment rollout is missing or has an unrecognised shape (the schema leaves it untyped).",
                     "Check the rollout on the experiment page."))
    else:
        ids = {o.id for o in opts}
        unknown = [v.multivariate_feature_option for v in ro.multivariate_feature_state_values if v.multivariate_feature_option not in ids]
        if unknown:
            out.append(f("LF104", "Rollout references unknown variation", Status.FAIL, H,
                         f"Rollout allocates traffic to variation id(s) {unknown} that feature '{feat.name}' does not have.",
                         "Fix the rollout on the experiment page."))
        else:
            alloc = ", ".join(f"id {v.multivariate_feature_option}: {v.percentage_allocation:g}%" for v in ro.multivariate_feature_state_values)
            out.append(f("LF104", "Experiment rollout", Status.PASS, I,
                         f"Verified live: enabled={ro.enabled}, {ro.rollout_percentage:g}% of traffic; variations {alloc or 'none'}; control gets the rest.",
                         "None"))
    if not cfg.metrics:
        out.append(f("LF105", "Experiment has no metrics", Status.FAIL, H,
                     f"Experiment {exp.id} has no metric, so no conversion can be measured.", "Attach a metric."))
    for m in cfg.metrics:
        if exp.id not in {e.id for e in m.experiments}:
            out.append(f("LF105", "Metric association mismatch", Status.FAIL, H,
                         f"Metric {m.id} does not list experiment {exp.id} among its experiments.",
                         "Re-attach the metric to the experiment."))
        if m.event is None:
            out.append(f("LF106", "Metric event name unavailable", Status.UNKNOWN, Severity.MEDIUM,
                         f"Metric {m.id} '{m.name}' has no event name in its definition; tracked events cannot be compared.",
                         "Inspect the metric definition in Flagsmith."))
        else:
            out.append(f("LF106", "Live metric event", Status.PASS, I,
                         f"Verified live: metric {m.id} '{m.name}' counts event '{m.event}' ({m.aggregation}, direction {m.direction}).",
                         "None"))
    if cfg.warehouses is None:
        out.append(f("LF110", "Warehouse connection", Status.UNKNOWN, Severity.MEDIUM,
                     f"Warehouse status could not be read ({cfg.warehouse_error}); event ingestion is not confirmed.",
                     "Check Settings > Warehouse in Flagsmith."))
    elif not cfg.warehouses:
        out.append(f("LF110", "No warehouse connection", Status.FAIL, H,
                     "No warehouse connection: Flagsmith's event ingestion rejects events for environments without one.",
                     "Connect a warehouse for this environment."))
    else:
        st = {w.status for w in cfg.warehouses}
        desc = "; ".join(f"{w.warehouse_type} id {w.id} status '{w.status}'"
                         + (f", {w.total_events_received} events received" if w.total_events_received is not None else "")
                         for w in cfg.warehouses)
        if "connected" in st:
            out.append(f("LF110", "Warehouse connection", Status.PASS, I, f"Verified live: {desc}.", "None"))
        elif st == {"errored"}:
            out.append(f("LF110", "Warehouse connection errored", Status.FAIL, H, f"Verified live: {desc}.",
                         "Fix the warehouse connection in Flagsmith."))
        else:
            out.append(f("LF110", "Warehouse not reported as connected", Status.UNKNOWN, Severity.MEDIUM,
                         f"Verified live: {desc}. The API does not report 'connected', so ingestion is not confirmed "
                         "(received-event counts are not proof that this experiment's events are ingested).",
                         "Check Settings > Warehouse in Flagsmith, then review and accept this finding."))
    return out


# --- repository vs live configuration -----------------------------------------------------------
_EXP_CALLS = "getExperimentFlag|useExperiment"

# --- LF002 scanning (Phase 1.4.2 corrective patch) ---------------------------------------------------------------
# Bounded work: every regex is anchored with bounded quantifiers; per `.value` occurrence the scanner reads at most
# fixed windows, and only comparison candidates (at most MAX_COMPARISONS_PER_FILE + 1 per file) are parsed further.
# This bound is for LF002 only; it says nothing about the other scanner rules.
#
# Operand rule (conservative, JavaScript/TypeScript precedence). `<var>.value OP 'x'` or `'x' OP <var>.value` is
# compared with the live values only when BOTH operands of OP are standalone:
#   * the literal side is exactly one string literal, optionally in parentheses, and the token on its far side binds
#     more loosely than equality, so `'x'.slice()`, `'x'[0]`, `'x' + y`, `y + 'x'` and `'x' as T` are not literals;
#   * the flag side is exactly `<var>.value` under the same rule, so `typeof flag.value`, `x + flag.value` and
#     `flag.value.trim()` are not the flag value.
# Anything dynamic, ambiguous, malformed, unterminated or wider than the window is UNKNOWN, never PASS.
MAX_FLAG_VARS = 64
MAX_COMPARISONS_PER_FILE = 200
_SCAN_WINDOW = 256      # flag-call window after a declaration
_OPERAND_WINDOW = 512   # characters read on each side of an operator (literal, parentheses, comments)
_MAX_PARENS = 8
_OPS = ("===", "!==", "==", "!=")  # longest first
_QUOTES = "'\"`"
_IDENT_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")
_FWD_CONTINUATION_WORDS = frozenset({"in", "instanceof", "as", "satisfies"})  # bind at least as tightly as ==
_BACK_STATEMENT_WORDS = frozenset({"return", "throw", "case"})
_DECL_RE = re.compile(r"\b(?:const|let|var)\s{1,32}([A-Za-z_$][\w$]{0,63})\s{0,32}=\s{0,32}(?:await\s{1,32})?")
_FLAG_CALL_RE = re.compile(r"(?:[\w$]{1,64}\.){0,4}getExperimentFlag\s{0,32}\(\s{0,32}(['\"`])")
_VARIANT_ADD_RE = re.compile(r"flagsmith\s+feature\s+variant\s+add\s+(\S+)")
_KEY_OPT_RE = re.compile(r"--key[ =]([\"']?)([^\s\"']+)\1")
_NO_OPERAND = object()


_AMBIG = object()  # comparison found in a lexically AMBIGUOUS span: reported UNKNOWN, never PASS/FAIL


def _flag_vars(text: str, name: str, lex: LexMap) -> tuple[dict[str, int], bool]:
    """Variables assigned from getExperimentFlag('<name>') in code -> offset just after the flag literal.
    truncated is True when a further distinct variable exists beyond MAX_FLAG_VARS (it is not analysed)."""
    found: dict[str, int] = {}
    for m in _DECL_RE.finditer(text):
        if lex.kind(m.start()) not in (CODE, AMBIGUOUS):  # a commented-out or quoted declaration
            continue
        c = _FLAG_CALL_RE.match(text, m.end(), min(len(text), m.end() + _SCAN_WINDOW))
        if c and text.startswith(name + c.group(1), c.end()):
            var = m.group(1)
            if var in found:
                continue
            if len(found) >= MAX_FLAG_VARS:
                return found, True
            found[var] = c.end() + len(name) + 1
    return found, False


def _skip_fwd(t: str, i: int, lim: int, lex: LexMap) -> tuple[int, bool]:
    """Skip whitespace and comments (as found by the lexer) from i, not past lim. Returns (index, crossed newline)."""
    nl = False
    while i < lim:
        c = t[i]
        if c.isspace():
            nl, i = nl or c == "\n", i + 1
            continue
        r = lex.region(i)
        if r and r[2] == COMMENT and r[0] == i:
            if r[1] > lim:
                return lim, nl
            nl, i = nl or t.find("\n", i, r[1]) != -1, r[1]
            continue
        break
    return i, nl


def _skip_back(t: str, i: int, lim: int, lex: LexMap) -> tuple[int, bool]:
    """Skip whitespace and comments (as found by the lexer) backwards from i (exclusive), not below lim."""
    nl = False
    while i > lim:
        c = t[i - 1]
        if c.isspace():
            nl, i = nl or c == "\n", i - 1
            continue
        r = lex.region(i - 1)
        if r and r[2] == COMMENT:
            if r[0] < lim:
                return lim, nl
            nl, i = nl or t.find("\n", r[0], i) != -1, r[0]
            continue
        break
    return i, nl


def _ends_operand_fwd(t: str, j: int, nl: bool) -> bool:
    """True if the token at j ends the operand before it (binds more loosely than equality), or is the end of file."""
    if j >= len(t):
        return True
    c = t[j]
    if c in ";,)]}:":
        return True
    if c == "?":  # `?:` and `??` end it; `?.` (optional member access) continues it
        return not (t.startswith("?.", j) and not t[j + 2:j + 3].isdigit())
    if c in "&|^":
        return True
    if c in "=!":  # another equality operator (left-associative) ends it; `=`, `=>`, `!` do not
        return t.startswith(("==", "!="), j)
    if nl and c in _IDENT_CHARS and not c.isdigit():  # automatic semicolon insertion before an identifier
        k = j
        while k < len(t) and k - j < 64 and t[k] in _IDENT_CHARS:
            k += 1
        return t[j:k] not in _FWD_CONTINUATION_WORDS
    return False


def _ends_operand_back(t: str, j: int, lim: int, lex: LexMap) -> bool:
    """True if the code token ending at j (exclusive) ends the operand after it, or j is the start of the file."""
    if j <= 0:
        return True
    if j <= lim or lex.kind(j - 1) != CODE:  # window exhausted, or the token is not plain code
        return False
    c = t[j - 1]
    if c in "([{,;:?&|^":
        return True
    if c == "=":  # assignment (incl. `+=`, `&&=`) ends it; `==`, `!=`, `<=`, `>=` do not
        return j < 2 or t[j - 2] not in "=!<>"
    if c == ">":  # arrow `=>` ends it; `>`, `>=`, `>>` do not
        return j >= 2 and t[j - 2] == "="
    if c in _IDENT_CHARS:
        k = j
        while k > max(lim, j - 64) and t[k - 1] in _IDENT_CHARS:
            k -= 1
        return t[k:j] in _BACK_STATEMENT_WORDS and (k == 0 or (t[k - 1] not in _IDENT_CHARS and t[k - 1] != "."))
    return False


def _escaped(t: str, k: int, lim: int) -> Optional[bool]:
    """Whether t[k] is preceded by an odd run of backslashes; None if the run reaches the window edge."""
    b, n = k - 1, 0
    while b >= lim and t[b] == "\\":
        n, b = n + 1, b - 1
    if b < lim and lim > 0:
        return None
    return n % 2 == 1


def _string_end(t: str, i: int, lim: int) -> int:
    """t[i] opens a string: index just after its closing quote, or -1 (unterminated or wider than the window)."""
    q, k = t[i], i + 1
    while k < lim:
        c = t[k]
        if c == "\\":
            k += 2
            continue
        if c == q:
            return k + 1
        if c == "\n" and q != "`":
            return -1
        k += 1
    return -1


def _string_start(t: str, e: int, lim: int) -> int:
    """t[e] closes a string: index of its opening quote, or -1 (escaped, unterminated or wider than the window)."""
    q = t[e]
    if _escaped(t, e, lim) is not False:
        return -1
    k = e - 1
    while k >= lim:
        c = t[k]
        if c == "\n" and q != "`":
            return -1
        if c == q:
            esc = _escaped(t, k, lim)
            if esc is None:
                return -1
            if not esc:
                return k
        k -= 1
    return -1


def _is_lexed_literal(lex: LexMap, start: int, end: int) -> bool:
    """The lexer independently recorded exactly [start, end) as one string or template literal."""
    r = lex.region(start)
    return r is not None and r[0] == start and r[1] == end and r[2] in (STRING, TEMPLATE)


def _literal_after(t: str, i: int, lex: LexMap) -> Any:
    """Right operand after an operator ending at i: its value if it is a standalone string literal, None if it is
    anything else, _NO_OPERAND if there is no operand."""
    lim = min(len(t), i + _OPERAND_WINDOW)
    i, _ = _skip_fwd(t, i, lim, lex)
    opens = 0
    while i < lim and t[i] == "(" and opens < _MAX_PARENS:
        opens += 1
        i, _ = _skip_fwd(t, i + 1, lim, lex)
    if i >= len(t) or (opens == 0 and t[i] in ";,)]}"):
        return _NO_OPERAND
    if i >= lim or t[i] not in _QUOTES:
        return None
    end = _string_end(t, i, lim)
    if end == -1 or not _is_lexed_literal(lex, i, end):
        return None
    value = literal(t[i:end])
    for _ in range(opens):
        end, _nl = _skip_fwd(t, end, lim, lex)
        if end >= lim or t[end] != ")":
            return None
        end += 1
    k, nl = _skip_fwd(t, end, lim, lex)
    if k >= lim and lim < len(t):
        return None
    return value if _ends_operand_fwd(t, k, nl) else None


def _literal_before(t: str, i: int, lex: LexMap) -> Any:
    """Left operand ending at i (just before an operator); same results as _literal_after."""
    lim = max(0, i - _OPERAND_WINDOW)
    i, _ = _skip_back(t, i, lim, lex)
    closes = 0
    while i > lim and t[i - 1] == ")" and closes < _MAX_PARENS:
        closes += 1
        i, _ = _skip_back(t, i - 1, lim, lex)
    if i <= 0 or (closes == 0 and t[i - 1] in "([{,;"):
        return _NO_OPERAND
    if i <= lim or t[i - 1] not in _QUOTES:
        return None
    start = _string_start(t, i - 1, lim)
    if start == -1 or not _is_lexed_literal(lex, start, i):
        return None
    value = literal(t[start:i])
    for _ in range(closes):
        start, _nl = _skip_back(t, start, lim, lex)
        if start <= lim or t[start - 1] != "(":
            return None
        start -= 1
    k, _ = _skip_back(t, start, lim, lex)
    return value if _ends_operand_back(t, k, lim, lex) else None


def _candidates(t: str, j: int, after: int, lex: LexMap, kind: str) -> list[tuple[int, Any]]:
    """Comparison candidates for the `<var>.value` spanning [j, after): (offset of var, literal or None). The
    operator must be in the same lexical context as the flag (`kind`: CODE or AMBIGUOUS)."""
    n, res = len(t), []
    lim_f, lim_b = min(n, after + _OPERAND_WINDOW), max(0, j - _OPERAND_WINDOW)
    p, _ = _skip_fwd(t, after, lim_f, lex)
    op = next((o for o in _OPS if t.startswith(o, p)), None)
    if op and lex.kind(p) == kind:  # <var>.value OP x: the flag side must itself be a standalone left operand
        v = _literal_after(t, p + len(op), lex)
        if v is not _NO_OPERAND:
            k, _ = _skip_back(t, j, lim_b, lex)
            res.append((j, v if _ends_operand_back(t, k, lim_b, lex) else None))
    p, _ = _skip_back(t, j, lim_b, lex)
    op = next((o for o in _OPS if t.endswith(o, 0, p)), None)
    if op and lex.kind(p - len(op)) == kind:  # x OP <var>.value: the flag side must be a standalone right operand
        v = _literal_before(t, p - len(op), lex)
        if v is not _NO_OPERAND:
            k, nl = _skip_fwd(t, after, lim_f, lex)
            ok = not (k >= lim_f and lim_f < n) and _ends_operand_fwd(t, k, nl)
            res.append((j, v if ok else None))
    return res


def _value_comparisons(text: str, flag_vars: dict[str, int], lex: LexMap) -> tuple[list[tuple[int, Any]], bool]:
    """(offset, literal / None / _AMBIG) for each comparison candidate involving `<var>.value` in code after <var>'s
    declaration. `.value` inside comments, strings, template text and regex literals is ignored; inside an AMBIGUOUS
    span it yields _AMBIG. truncated is True when a candidate exists beyond MAX_COMPARISONS_PER_FILE, including
    when one occurrence yields two candidates across the boundary."""
    out: list[tuple[int, Any]] = []
    i = text.find(".value")
    while i != -1:
        after = i + 6
        if after >= len(text) or text[after] not in _IDENT_CHARS:  # `.value`, not `.valueOf`
            kind = lex.kind(i)
            j, lim = i, max(0, i - 64)
            while j > lim and text[j - 1] in _IDENT_CHARS:
                j -= 1
            var = text[j:i]
            if (kind in (CODE, AMBIGUOUS) and lex.kind(j) == kind and var in flag_vars and i >= flag_vars[var]
                    and (j == 0 or text[j - 1] not in _IDENT_CHARS)):
                for off, value in _candidates(text, j, after, lex, kind):
                    if len(out) >= MAX_COMPARISONS_PER_FILE:
                        return out, True
                    out.append((off, _AMBIG if kind == AMBIGUOUS else value))
        i = text.find(".value", i + 1)
    return out, False


def _exp_calls(ctx: Context):
    for src in ctx.js:
        for c in find_calls(src, _EXP_CALLS):
            yield src, c


def lf001_feature_reference(cfg: LiveConfig) -> Callable[[Context], list[Finding]]:
    name, eid = cfg.feature.name, cfg.experiment.id

    def rule(ctx: Context) -> list[Finding]:
        calls = list(_exp_calls(ctx))
        if not calls:
            return [f("LF001", "Live experiment flag read", Status.UNKNOWN, Severity.MEDIUM,
                      f"No getExperimentFlag/useExperiment call in JS/TS (other languages are not scanned), so the "
                      f"repository's exposure point for '{name}' is not established.",
                      f"Read the flag with getExperimentFlag('{name}') where the user sees the change.")]
        out: list[Finding] = []
        others: list[tuple[Source, int, str]] = []
        hit = False
        for src, c in calls:
            lit = literal(c.args[0]) if c.args else None
            if lit is None:
                out.append(f("LF001", "Dynamic experiment flag name", Status.UNKNOWN, Severity.MEDIUM,
                             "The flag name is not a string literal, so it cannot be matched to the live experiment.",
                             f"Use the literal '{name}'.", src, c.line))
            elif lit == name:
                hit = True
                out.append(f("LF001", "Reads the live experiment flag", Status.PASS, Severity.INFO,
                             f"{c.name}('{lit}') matches the feature of experiment {eid} exactly (records the exposure).",
                             "None", src, c.line))
            elif lit.lower() == name.lower():
                out.append(f("LF001", "Experiment flag case mismatch", Status.FAIL, Severity.HIGH,
                             f"Code reads '{lit}' but experiment {eid} runs on '{name}'; flag names are exact.",
                             f"Change '{lit}' to '{name}'.", src, c.line, fixable=True,
                             meta={"fix": "replace_literal", "old": lit, "new": name}))
            else:
                others.append((src, c.line, lit))
        if not hit and not any(x.status == Status.FAIL for x in out) and others:
            src, line, lit = others[0]
            single = len({o[2] for o in others}) == 1 and len(others) == 1
            out.append(f("LF001", "Live experiment flag never read", Status.FAIL, Severity.HIGH,
                         f"Experiment {eid} runs on '{name}', but the repository's experiment-flag calls read "
                         f"{', '.join(sorted({repr(o[2]) for o in others}))}. No exposure for '{name}' is recorded by this code, "
                         "so the experiment receives no data from it.",
                         f"If {src.rel}:{line} is this experiment's exposure point, change '{lit}' to '{name}'.",
                         src, line, fixable=single,
                         meta={"fix": "replace_literal", "old": lit, "new": name} if single else {}))
        return out
    return rule


def lf002_variation_references(cfg: LiveConfig) -> Callable[[Context], list[Finding]]:
    name = cfg.feature.name
    opts = cfg.feature.multivariate_options
    keys = {o.key for o in opts if o.key}
    values = {o.value for o in opts if o.value is not None}
    control = cfg.feature.initial_value
    describe = ", ".join(f"value {o.value!r} (key '{o.key}', id {o.id})" for o in opts)

    def rule(ctx: Context) -> list[Finding]:
        out: list[Finding] = []
        for src in ctx.shell:  # explicit key references: a mismatch here is unambiguous
            for line, text in logical_lines(src):
                m = _VARIANT_ADD_RE.search(text)
                if not m or m.group(1).strip("\"'") != name:
                    continue
                km = _KEY_OPT_RE.search(text, m.end())
                if not km:
                    continue
                k = km.group(2)
                if k in keys:
                    out.append(f("LF002", "Variation key exists live", Status.PASS, Severity.INFO,
                                 f"--key {k} matches a live variation key of '{name}'.", "None", src, line))
                else:
                    out.append(f("LF002", "Variation key not in live configuration", Status.FAIL, Severity.HIGH,
                                 f"--key {k} is not a key of '{name}' in Flagsmith (live keys: {', '.join(sorted(keys)) or 'none'}).",
                                 "Use a live key, or recreate the variation in Flagsmith.", src, line))
        for src in ctx.js:  # value comparisons on a variable assigned from the live experiment flag
            flag_vars, vars_truncated = _flag_vars(src.text, name, src.lex)
            if vars_truncated:
                out.append(f("LF002", "Flag variable limit reached", Status.UNKNOWN, Severity.MEDIUM,
                             f"More than {MAX_FLAG_VARS} variables hold the experiment flag; comparisons on the others "
                             "were not checked, so variation handling in this file is incomplete.",
                             "Review the remaining comparisons manually, then accept this finding.", file=src.rel))
            if not flag_vars:
                continue
            comparisons, truncated = _value_comparisons(src.text, flag_vars, src.lex)
            if truncated:
                out.append(f("LF002", "Variation comparison limit reached", Status.UNKNOWN, Severity.MEDIUM,
                             f"More than {MAX_COMPARISONS_PER_FILE} comparisons with the flag value; the rest were not "
                             "checked, so a wrong value there would not be reported.",
                             "Review the remaining comparisons manually, then accept this finding.", file=src.rel))
            for offset, lit in comparisons:
                line = src.line_of(offset)
                if lit is _AMBIG:
                    out.append(f("LF002", "Comparison in ambiguous lexical context", Status.UNKNOWN, Severity.MEDIUM,
                                 "The scanner cannot tell whether this comparison is code or text inside a string, "
                                 "comment or regex literal (lexical analysis lost sync earlier in the file).",
                                 "Review this comparison manually.", src, line))
                elif lit is None:
                    out.append(f("LF002", "Dynamic variation comparison", Status.UNKNOWN, Severity.LOW,
                                 "Not a standalone `<flag>.value` vs string-literal comparison (non-literal operand, larger "
                                 "expression or ambiguous syntax); it cannot be checked against the live variations.",
                                 f"Compare with a live value: {describe}.", src, line))
                elif lit in values or lit == control:
                    out.append(f("LF002", "Compares a live variation value", Status.PASS, Severity.INFO,
                                 f"HEURISTIC: '{lit}' is a live value of '{name}'. Branch logic is not analysed.",
                                 "None", src, line, heuristic=True))
                elif lit in keys:
                    out.append(f("LF002", "Compares a variation key, not its value", Status.FAIL, Severity.HIGH,
                                 f"HEURISTIC: '{lit}' is a variation key, but the SDK returns the variation value; "
                                 f"live variations: {describe}.", "Compare with the variation's value.",
                                 src, line, heuristic=True))
                else:
                    out.append(f("LF002", "Variation value not in live configuration", Status.FAIL, Severity.HIGH,
                                 f"HEURISTIC: '{lit}' is not a value of '{name}' (live: {describe}; control {control!r}), "
                                 "so this branch never runs for any variation.",
                                 "Compare with a live variation value.", src, line, heuristic=True))
        if not out:
            out.append(f("LF002", "Variation references", Status.UNKNOWN, Severity.INFO,
                         f"No static reference to the variations of '{name}' (shell --key or <flag>.value comparison); "
                         "per-variation behaviour in code is not verified.",
                         f"Live variations: {describe or 'none'}. Review that the code handles each."))
        return out
    return rule


# --- report -------------------------------------------------------------------------------------
Provenance = Literal["live", "snapshot", "static-vs-live", "static", "heuristic", "unknown"]
_LIVE_COMPARED = {"LF001", "LF002", "RF003"}


def provenance(x: Finding) -> Provenance:
    if x.status == Status.UNKNOWN:
        return "unknown"
    if x.heuristic:
        return "heuristic"
    if x.rule_id.startswith("LF1"):
        return "live"
    return "static-vs-live" if x.rule_id in _LIVE_COMPARED else "static"


class AuditItem(BaseModel):
    provenance: Provenance
    finding: Finding


class LiveAuditReport(BaseModel):
    experiment: dict[str, Any]
    repository: str
    synthetic_repository: bool
    items: list[AuditItem]
    verdict: VerdictReport
    requests: list[str]
    flagsmith_source: Literal["live", "snapshot"] = "live"
    snapshot: Optional[dict[str, Any]] = None


_RELABEL = [(re.compile(r"\bVerified live\b"), "From the Flagsmith snapshot"),
            (re.compile(r"\bexists live\b"), "exists in the snapshot"),
            (re.compile(r"\blive\b"), "snapshot"), (re.compile(r"\bLive\b"), "Snapshot")]


def _relabel(text: str) -> str:
    """Snapshot mode: never call captured configuration 'live' (it was not re-read from Flagsmith)."""
    for rx, new in _RELABEL:
        text = rx.sub(new, text)
    return text


_FIXTURES = (Path(__file__).resolve().parents[2] / "fixtures")


def _is_fixture(root: Path) -> bool:
    try:
        root.resolve().relative_to(_FIXTURES)
        return True
    except ValueError:
        return False


def audit(cfg: LiveConfig, root: Path, exclude: Optional[list[str]] = None,
          accepted: tuple[str, ...] = ()) -> tuple[LiveAuditReport, ScanReport]:
    events = [m.event for m in cfg.metrics if m.event]
    rep = scan(root, events, exclude, extra_rules=[lf001_feature_reference(cfg), lf002_variation_references(cfg)])
    live = audit_config(cfg)
    scanned = rep.findings
    # RF002's "no variant-add commands in the repo" UNKNOWN only asks for the keys to be checked in Flagsmith;
    # once LF103 has verified them live, that request is answered (any other RF002 result is kept).
    if any(x.rule_id == "LF103" and x.status == Status.PASS for x in live):
        scanned = [x for x in scanned if not (x.rule_id == "RF002" and x.status == Status.UNKNOWN and x.file is None)]
    if cfg.source == "snapshot":
        def rl(x: Finding) -> Finding:
            return x.model_copy(update={"title": _relabel(x.title), "explanation": _relabel(x.explanation),
                                        "remediation": _relabel(x.remediation)})
        live = [rl(x) for x in live]
        scanned = [rl(x) if x.rule_id.startswith("LF") else x for x in scanned]
    combined = rep.model_copy(update={"findings": live + scanned})
    v = build_verdict(combined, None, "none", accepted)  # no verified Flagsmith decision: never SHIP-ELIGIBLE
    exp = cfg.experiment
    if cfg.source == "snapshot":
        when = cfg.snapshot_info.get("captured_at") or "an unrecorded time"
        v.reasons.append(f"Experiment status in the Flagsmith snapshot is '{exp.status}' (captured {when}; not re-read "
                         "from Flagsmith). REFEREE extracts no winning/losing decision and computes no statistics.")
    else:
        v.reasons.append(f"Live experiment status is '{exp.status}' (read from Flagsmith). Flagsmith's results schema "
                         "is not documented, so REFEREE extracts no winning/losing decision and computes no statistics.")
    if exp.rollout_decision:
        v.reasons.append(f"Flagsmith records a rollout decision '{exp.rollout_decision}' (a recorded human choice, "
                         "not a statistical result).")
    summary = {"id": exp.id, "name": exp.name, "status": exp.status, "started_at": exp.started_at,
               "ended_at": exp.ended_at, "project_id": cfg.project_id, "environment": cfg.environment_name,
               "environment_id": cfg.environment_id,
               "feature": {"id": cfg.feature.id, "name": cfg.feature.name, "type": cfg.feature.type,
                           "control_value": cfg.feature.initial_value,
                           "variations": [{"id": o.id, "key": o.key, "value": o.value} for o in cfg.feature.multivariate_options]},
               "metrics": [{"id": m.id, "name": m.name, "event": m.event, "aggregation": m.aggregation,
                            "direction": m.direction} for m in cfg.metrics],
               "warehouse": ([{"id": w.id, "type": w.warehouse_type, "status": w.status} for w in cfg.warehouses]
                             if cfg.warehouses is not None else f"unavailable ({cfg.warehouse_error})")}
    snap = cfg.source == "snapshot"
    items = [AuditItem(provenance="snapshot" if snap and provenance(x) == "live" else provenance(x), finding=x)
             for x in combined.findings]
    report = LiveAuditReport(experiment=summary, repository=rep.root, synthetic_repository=_is_fixture(root),
                             items=items, verdict=v, requests=list(cfg.requests), flagsmith_source=cfg.source,
                             snapshot=dict(cfg.snapshot_info) if snap else None)
    return report, combined
