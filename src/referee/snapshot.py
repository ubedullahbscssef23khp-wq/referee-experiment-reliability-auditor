"""Flagsmith configuration snapshots: offline input for the experiment audit.

The developer captures the experiment's configuration with the official Flagsmith CLI, using read-only GET
requests that they run themselves (`referee experiment --snapshot DIR` prints the exact commands). REFEREE then
reads those files and makes **no network request**. That avoids the unverified part of the live mode, which is how
the CLI chooses its destination when REFEREE starts it.

The files go through the same strict validation as live responses (`live.retrieve`): documented schema only, no type
coercion, cross-checked ids. Every finding derived from them is labelled as coming from a snapshot, never "live".

Snapshot directory (file names are fixed; nothing else in the directory is read):
  experiment.json              GET api/v1/environments/<env>/experiments/<experiment>/
  feature.json                 GET api/v1/projects/<project>/features/<feature>/
  metric-<metric id>.json      GET api/v1/environments/<env>/experiment-metrics/<metric>/   (one per metric)
  warehouse-connections.json   GET api/v1/environments/<env>/warehouse-connections/         (optional)
  snapshot.json                optional manifest: {"project": int, "experiment": int, "environment_name": str,
                               "captured_at": str, "synthetic": bool, "note": str}
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from .adapter import sanitize_text
from .live import API_URL, MAX_RESPONSE_BYTES, LiveError

SNAPSHOT_FORMAT = "referee-flagsmith-snapshot/1"
ENV_PLACEHOLDER = "$FLAGSMITH_ENVIRONMENT"   # shown in capture commands; REFEREE never needs the key itself
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_FILES = {"experiment": "experiment.json", "feature": "feature.json", "warehouses": "warehouse-connections.json"}
_PATHS = {"experiment": "api/v1/environments/{env}/experiments/{experiment}/",
          "feature": "api/v1/projects/{project}/features/{feature}/",
          "metric": "api/v1/environments/{env}/experiment-metrics/{metric}/",
          "warehouses": "api/v1/environments/{env}/warehouse-connections/"}
_MANIFEST_KEYS = {"format": str, "project": int, "experiment": int, "environment_name": str, "captured_at": str,
                  "synthetic": bool, "note": str}


def _redirect(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def file_name(endpoint: str, **params: Any) -> str:
    return f"metric-{int(params['metric'])}.json" if endpoint == "metric" else _FILES[endpoint]


def capture_command(directory: Path, endpoint: str, **params: Any) -> str:
    """The read-only CLI command that produces one snapshot file. The environment key stays a shell variable."""
    path = _PATHS[endpoint].format(env=ENV_PLACEHOLDER, **{k: v for k, v in params.items() if k != "env"})
    return (f'flagsmith api "{path}" -X GET --api-url {API_URL} --no-input > '
            f'"{(directory / file_name(endpoint, **params)).as_posix()}"')


def _check_dir(directory: Path) -> Path:
    try:
        st = os.lstat(directory)
    except OSError:
        raise LiveError("not_found", f"snapshot directory not found: {directory.name}") from None
    if _redirect(st) or not stat.S_ISDIR(st.st_mode):
        raise LiveError("isolation", "the snapshot path must be a real directory (not a link, junction or file)")
    return directory.resolve()


def _decode(raw: bytes) -> str:
    """Accept UTF-8 (with or without BOM) and UTF-16 with BOM: Windows PowerShell 5.1 writes `>` output as UTF-16."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def read_json(directory: Path, name: str) -> Any:
    """Read one snapshot file safely. Raises LiveError(not_found/isolation/too_large/invalid_json)."""
    p = directory / name
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        raise LiveError("not_found", f"{name} is missing from the snapshot") from None
    except OSError as e:
        raise LiveError("error", f"{name} cannot be read ({e.strerror or type(e).__name__})") from None
    if _redirect(st) or not stat.S_ISREG(st.st_mode):
        raise LiveError("isolation", f"{name} is not a regular file (links and junctions are not followed)")
    if st.st_nlink > 1:
        raise LiveError("isolation", f"{name} is hard-linked; its content may live elsewhere, so it is not read")
    if st.st_size > MAX_RESPONSE_BYTES:
        raise LiveError("too_large", f"{name} exceeds {MAX_RESPONSE_BYTES} bytes")
    try:
        with open(p, "rb") as fh:
            # the opened file must be the one checked above (no swap to a link or other file in between)
            ost = os.fstat(fh.fileno())
            if (ost.st_dev, ost.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISREG(ost.st_mode) or ost.st_nlink > 1:
                raise LiveError("isolation", f"{name} changed while it was being read; it was not used")
            raw = fh.read(MAX_RESPONSE_BYTES + 1)
    except OSError as e:
        raise LiveError("error", f"{name} cannot be read ({e.strerror or type(e).__name__})") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise LiveError("too_large", f"{name} exceeds {MAX_RESPONSE_BYTES} bytes")
    try:
        data = json.loads(_decode(raw))
    except (ValueError, RecursionError, UnicodeDecodeError):
        raise LiveError("invalid_json", f"{name} is not valid JSON (was the CLI output captured completely?)") from None
    if isinstance(data, dict) and set(data) == {"detail"}:  # the CLI printed an API error body, not the resource
        detail = sanitize_text(str(data["detail"]))[:120]
        raise LiveError("schema", f"{name} holds a Flagsmith error response, not the resource ({detail!r}); "
                                  "re-capture it after fixing access")
    return data


def read_manifest(directory: Path) -> dict[str, Any]:
    if not os.path.lexists(directory / "snapshot.json"):
        return {}
    data = read_json(directory, "snapshot.json")
    if not isinstance(data, dict):
        raise LiveError("schema", "snapshot.json must be a JSON object")
    out: dict[str, Any] = {}
    for k, typ in _MANIFEST_KEYS.items():
        if k in data:
            v = data[k]
            if type(v) is not typ:  # strict: no bool-as-int, no numeric strings
                raise LiveError("schema", f"snapshot.json field {k!r} must be {typ.__name__}")
            out[k] = v if typ is not str else sanitize_text(v)[:200]
    if out.get("format", SNAPSHOT_FORMAT) != SNAPSHOT_FORMAT:
        raise LiveError("schema", f"unsupported snapshot format {out['format']!r} (expected {SNAPSHOT_FORMAT})")
    return out


class SnapshotClient:
    """Duck-types the part of `live.ReadOnlyClient` that `live.retrieve` uses, answering from snapshot files.
    It never starts a process and never opens a socket."""

    real_cli = False
    ENV_TOKEN = "snapshot"   # passed to retrieve() as the environment "key"; matches no file and is never shown

    def __init__(self, directory: Path) -> None:
        self.directory = _check_dir(Path(directory))
        self.secrets: set[str] = set()
        self.log: list[str] = []
        self.missing: list[str] = []   # capture commands for files that are not there yet

    def get(self, endpoint: str, **params: Any) -> Any:
        if endpoint not in _PATHS:
            raise LiveError("forbidden_operation", f"endpoint {endpoint!r} is not part of a snapshot")
        name = file_name(endpoint, **params)
        try:
            data = read_json(self.directory, name)
        except LiveError as e:
            self.log.append(f"read {name} -> {e.kind}")
            if e.kind == "not_found":
                self.missing.append(capture_command(self.directory, endpoint, **params))
            raise
        self.log.append(f"read {name} -> ok")
        return data


def is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def missing_capture_commands(directory: Path, project: int, experiment: int) -> tuple[list[str], list[str]]:
    """(required, optional) capture commands for the files that are not in the snapshot yet. Feature and metric ids
    are taken from experiment.json when it is present and readable; nothing in it is trusted beyond integer ids."""
    def absent(name: str) -> bool:
        return not os.path.lexists(directory / name)
    required: list[str] = []
    if absent("experiment.json"):
        return [capture_command(directory, "experiment", experiment=experiment)], []
    try:
        exp = read_json(directory, "experiment.json")
    except LiveError:
        return [], []
    feature = exp.get("feature", {}).get("id") if isinstance(exp, dict) and isinstance(exp.get("feature"), dict) else None
    if type(feature) is int and absent("feature.json"):
        required.append(capture_command(directory, "feature", project=project, feature=feature))
    metrics = exp.get("metrics") if isinstance(exp, dict) else None
    for ref in metrics if isinstance(metrics, list) else []:
        mid = ref.get("metric") if isinstance(ref, dict) else None
        if type(mid) is int and absent(f"metric-{mid}.json"):
            required.append(capture_command(directory, "metric", metric=mid))
    optional = [capture_command(directory, "warehouses")] if absent("warehouse-connections.json") else []
    return required, optional
