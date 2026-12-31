"""Attach trusted, normalized local metadata to already collected observations."""

import json
import os
import re
import stat
from collections import Counter
from pathlib import Path

from .errors import ContractViolation
from .evidence import parse_time

_MAX_BYTES = 256 * 1024
_MAX_ROWS = 256
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
_REVISION = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:+-]{0,254}")
_KINDS = ("feature_flag", "config")
_FIELDS = {"trace_operation", "stack_frame", "sql_call_counts",
           "revision_change", "runtime_revisions"}
_COUNT_FIELDS = ("calls", "requests", "baseline_calls", "baseline_requests")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate metadata key")
        result[key] = value
    return result


def _read_rows(binding):
    env = binding.get("runtime_metadata_env")
    raw = os.environ.get(env) if isinstance(env, str) and _ENV_NAME.fullmatch(env) else None
    if not raw or raw.replace("\\", "/").startswith("//"):
        return []
    path = Path(raw)
    if not path.is_absolute():
        return []
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return []
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
                return []
            data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            return []
        rows = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (OSError, ValueError, RecursionError):
        return []
    return rows if isinstance(rows, list) and len(rows) <= _MAX_ROWS else []


def _revision(value):
    return isinstance(value, str) and _REVISION.fullmatch(value)


def _allowlists(binding):
    operations, frames, revisions = set(), set(), {}
    functions = binding.get("functions")
    for item in functions[:32] if isinstance(functions, list) else ():
        if not isinstance(item, dict):
            continue
        aliases = item.get("operations")
        if isinstance(aliases, list):
            operations.update(alias for alias in aliases[:32] if isinstance(alias, str))
        frame = (item.get("file"), item.get("function"))
        if all(isinstance(value, str) for value in frame):
            frames.add(frame)
    mappings = binding.get("revisions")
    for item in mappings[:32] if isinstance(mappings, list) else ():
        if not isinstance(item, dict):
            continue
        kind, key, subjects = item.get("kind"), item.get("key"), item.get("subjects")
        if kind in _KINDS and isinstance(key, str) and isinstance(subjects, list):
            revisions.setdefault((kind, key), set()).update(
                subject for subject in subjects[:32] if isinstance(subject, str)
            )
    return operations, frames, revisions


def _normalized(row, operations, frames, revisions):
    fields = {}
    operation = row.get("trace_operation")
    if isinstance(operation, str) and operation in operations:
        fields["trace_operation"] = operation
    frame = row.get("stack_frame")
    if isinstance(frame, dict):
        pair = (frame.get("file"), frame.get("function"))
        if all(isinstance(value, str) for value in pair) and pair in frames:
            fields["stack_frame"] = dict(zip(("file", "function"), pair))
    counts = row.get("sql_call_counts")
    if "trace_operation" in fields and isinstance(counts, dict):
        values = {key: counts.get(key) for key in _COUNT_FIELDS}
        if all(type(value) is int and 0 <= value <= 2**31 - 1 for value in values.values()):
            fields["sql_call_counts"] = values
    event = row.get("revision_change")
    if isinstance(event, dict):
        kind, key = event.get("kind"), event.get("key")
        if kind in _KINDS and isinstance(key, str) and (kind, key) in revisions:
            # An incomplete event must still bound an earlier revision overlap.
            fields["revision_change"] = {"kind": kind, "key": key}
            for name in ("before", "after"):
                if _revision(event.get(name)):
                    fields["revision_change"][name] = event[name]
    runtime = row.get("runtime_revisions")
    if isinstance(runtime, dict):
        for (kind, key), subjects in revisions.items():
            values = runtime.get(kind)
            if row["subject"] in subjects and isinstance(values, dict) and _revision(values.get(key)):
                fields.setdefault("runtime_revisions", {}).setdefault(kind, {})[key] = values[key]
    return fields


def enrich_runtime_metadata(rows, binding, scope):
    """Join metadata on explicit scope and exact observation identity and instant."""
    if not rows:
        return rows
    records = _read_rows(binding)
    if not records:
        return rows
    identities = {(at, row["evidence_id"], row["subject"]) for at, row in rows}
    observed_ids = Counter(row["evidence_id"] for _, row in rows)
    matched = {}
    for record in records:
        if not isinstance(record, dict) or any(record.get(key) != value for key, value in scope.items()):
            continue
        evidence_id, subject = record.get("evidence_id"), record.get("subject")
        if not isinstance(evidence_id, str) or not isinstance(subject, str):
            continue
        try:
            at = parse_time(record.get("at"), "at")
        except (ContractViolation, OverflowError):
            continue
        identity = (at, evidence_id, subject)
        if identity in identities:
            if identity in matched:
                return rows
            matched[identity] = record
    allowlists = _allowlists(binding)
    enriched = []
    for at, row in rows:
        evidence_id = row["evidence_id"]
        record = matched.get((at, evidence_id, row["subject"]))
        if record is not None and observed_ids[evidence_id] == 1 and _FIELDS.isdisjoint(row):
            row = {**row, **_normalized(record, *allowlists)}
        enriched.append((at, row))
    return enriched
