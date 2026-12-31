"""Correlate scoped observations with changed functions in a local Git repository."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .code_change_metadata import FULL_SHA
from .deployment_changes import MAX_WINDOW
from .errors import ContractViolation
from .evidence import parse_time
from .postgresql import _connection
from .runtime_metadata_adapter import enrich_runtime_metadata

_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+<>-]{0,254}")
_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_MAX_BLOB = 256 * 1024
_MAX_CHANGES = 16
_MAX_RESULTS = 32
_MAX_LOOKBACK_SECONDS = 24 * 60 * 60
_MAX_GIT_SECONDS = 30
_MAX_GIT_CALLS = 128
_MAX_FILES = 16
_MAX_OBSERVATIONS = 256
_REVISION_KINDS = ("feature_flag", "config")
_CHECKOUT_MOUNT = "/run/agent-rca/git/checkout"


def _identifier(value):
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value)


def _path(value):
    return (
        isinstance(value, str) and len(value) <= 255 and _PATH.fullmatch(value)
        and not {".", "..", ".git"}.intersection(value.lower().split("/"))
    )


class _GitBudget:
    def __init__(self, repo):
        self.repo = repo
        self.command = ["git", "-C", str(repo)]
        # The read-only Compose mount may be owned by a different host UID.
        # Keep system/global config disabled and trust only this deployment path.
        if sys.platform == "linux" and str(repo) == _CHECKOUT_MOUNT:
            self.command.extend(("-c", f"safe.directory={_CHECKOUT_MOUNT}"))
        self.deadline = time.monotonic() + _MAX_GIT_SECONDS
        self.calls = 0
        # Keep Git in the configured repository and prevent promisor fetches.
        self.env = {key: value for key, value in os.environ.items()
                    if not key.upper().startswith("GIT_")}
        self.env.update(
            GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0",
            GIT_NO_REPLACE_OBJECTS="1", GIT_LITERAL_PATHSPECS="1",
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0",
        )

    @property
    def exhausted(self):
        return self.calls >= _MAX_GIT_CALLS or time.monotonic() >= self.deadline

    def __call__(self, *args):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self.calls >= _MAX_GIT_CALLS:
            return None
        self.calls += 1
        try:
            result = subprocess.run(
                [*self.command, *args], capture_output=True, env=self.env,
                timeout=min(5, remaining), check=True,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout


def _blob(git, revision, file):
    spec = f"{revision}:{file}"
    size = git("cat-file", "-s", spec)
    if size is None or not size.strip().isdigit() or int(size) > _MAX_BLOB:
        return None
    return git("cat-file", "blob", spec)


def _function_ranges(source, file, revision, mappings):
    if source is None:
        return {}
    ranges = {}
    if file.endswith(".py"):
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            return {}

        class Functions(ast.NodeVisitor):
            prefix = ""

            def visit_scope(self, node):
                parent = self.prefix
                name = parent + node.name
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    first = min([node.lineno, *(item.lineno for item in node.decorator_list)])
                    # Multiple definitions of a qualified name are ambiguous.
                    ranges[name] = None if name in ranges else (first, node.end_lineno)
                self.prefix = name + "."
                self.generic_visit(node)
                self.prefix = parent

            visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = visit_scope

        try:
            Functions().visit(tree)
        except RecursionError:
            return {}
    else:
        line_count = len(source.splitlines())
        for item in mappings:
            revisions = item.get("ranges")
            span = revisions.get(revision) if isinstance(revisions, dict) else None
            if (isinstance(span, list) and len(span) == 2
                and all(type(number) is int for number in span)
                and 1 <= span[0] <= span[1] <= line_count):
                ranges[item["function"]] = tuple(span)
    return ranges


def _file_hunks(git, before, after, file):
    old = _blob(git, before, file)
    new = _blob(git, after, file)
    # A single absent path can be an addition or deletion. Git supplies no
    # usable function attribution for that side.
    if old is None and new is None:
        return None
    # Distinguish absent paths from unreadable or oversized objects.
    for revision, source in ((before, old), (after, new)):
        if source is None and git("ls-tree", revision, "--", file) != b"":
            return None
    patch = git(
        "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
        "--no-color", "--diff-algorithm=myers", "--unified=0", "--no-indent-heuristic",
        "--inter-hunk-context=0", before, after, "--", file,
    )
    if not patch:
        return None
    hunks = []
    for line in patch.split(b"\n"):
        match = _HUNK.match(line)
        if match:
            old_line, old_count, new_line, new_count = match.groups()
            hunks.append(((int(old_line), int(old_count or b"1")),
                          (int(new_line), int(new_count or b"1"))))
    return old, new, hunks


def _deployments(connect, scope, start, end):
    cutoff = datetime.now(timezone.utc)
    with _connection(connect) as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            (SELECT change_id, deployed_at, git_commit, version FROM deployment_changes
             WHERE (cluster_id, namespace, service) = (%s, %s, %s)
                 AND deployed_at < %s AND recorded_at <= %s
             ORDER BY deployed_at DESC, change_id DESC LIMIT 2)
            UNION ALL
            (SELECT change_id, deployed_at, git_commit, version FROM deployment_changes
             WHERE (cluster_id, namespace, service) = (%s, %s, %s)
                 AND deployed_at BETWEEN %s AND %s AND recorded_at <= %s
             ORDER BY deployed_at, change_id LIMIT %s)
            ORDER BY deployed_at, change_id
            """,
            (*scope, start, cutoff, *scope, start, end, cutoff, _MAX_CHANGES + 1),
        )
        return cursor.fetchall()


def _observed(observations, scope, service, start, end):
    rows = []
    for item in observations[:_MAX_OBSERVATIONS]:
        if not isinstance(item, dict) or item.get("service") != service or any(
            item.get(key, value) != value for key, value in scope.items()
        ):
            continue
        subject, evidence_id = item.get("subject"), item.get("evidence_id")
        if not (_identifier(subject) and _identifier(evidence_id)):
            continue
        try:
            at = parse_time(item.get("at"), "at")
        except ContractViolation:
            continue
        if start <= at <= end:
            rows.append((at, item))
    return rows


def _revision_overlaps(rows, binding, identity):
    """Link an allowlisted revision event to later observations carrying its revision."""
    mappings = binding.get("revisions")
    if not isinstance(mappings, list):
        return []
    results = []
    for mapping in mappings[:32]:
        if not isinstance(mapping, dict):
            continue
        kind, key, subjects = (mapping.get(field) for field in ("kind", "key", "subjects"))
        if kind not in _REVISION_KINDS or not _identifier(key) or not isinstance(subjects, list):
            continue
        aliases = {subject for subject in subjects[:32] if _identifier(subject)}
        events, runtime = [], []
        for at, row in rows:
            event = row.get("revision_change")
            if isinstance(event, dict) and event.get("kind") == kind and event.get("key") == key:
                # Keep incomplete events as temporal boundaries.
                events.append((at, row, event.get("before"), event.get("after")))
            values = row.get("runtime_revisions")
            revisions = values.get(kind) if isinstance(values, dict) else None
            if row["subject"] in aliases and isinstance(revisions, dict) and _identifier(revisions.get(key)):
                runtime.append((at, row, revisions[key]))
        events.sort(key=lambda item: item[0])
        for index, (at, event, before, after) in enumerate(events):
            if not (_identifier(before) and _identifier(after) and before != after):
                continue
            if index and events[index - 1][0] == at:
                continue
            next_at = events[index + 1][0] if index + 1 < len(events) else None
            matching = {
                row["evidence_id"] for observed_at, row, revision in runtime
                if at <= observed_at and (next_at is None or observed_at < next_at)
                and revision == after and row["evidence_id"] != event["evidence_id"]
                and (event.get("version") is None or row.get("version") == event["version"])
            }
            if matching:
                results.append({
                    **identity, "assessment": "revision-observation-overlap",
                    "revision_kind": kind, "revision_key": key, "changed_at": at.isoformat(),
                    "evidence_ids": [event["evidence_id"], *sorted(matching)[:31]],
                })
                if len(results) == _MAX_RESULTS:
                    return results
    return results


def _increased_sql(counts):
    """Compare per-request calls from paired cohorts of the same operation."""
    if not isinstance(counts, dict):
        return False
    calls, requests, baseline_calls, baseline_requests = (
        counts.get(field) for field in ("calls", "requests", "baseline_calls", "baseline_requests")
    )
    return (
        all(type(value) is int and 0 <= value <= 2**31 - 1
            for value in (calls, requests, baseline_calls, baseline_requests))
        and requests > 0 and baseline_requests > 0 and calls > requests
        and calls * baseline_requests > baseline_calls * requests
    )


def _trace_matches(row, item):
    operation = row.get("trace_operation")
    frame = row.get("stack_frame")
    operations = item.get("operations")
    by_operation = bool(
        _identifier(operation) and isinstance(operations, list) and operation in operations[:32]
    )
    by_frame = (
        isinstance(frame, dict) and frame.get("file") == item["file"]
        and frame.get("function") == item["function"]
    )
    return by_operation, by_frame


def _loop_call_spans(source):
    """Find Python call sites inside loop bodies without crossing function boundaries."""
    if source is None:
        return {}
    try:
        tree = ast.parse(source)
        spans = defaultdict(list)

        class Calls(ast.NodeVisitor):
            in_loop = False
            scope = ""

            def visit_scope(self, node):
                parent, parent_scope = self.in_loop, self.scope
                name = node.name if hasattr(node, "name") else "<lambda>"
                self.scope = f"{parent_scope}.{name}" if parent_scope else name
                self.in_loop = False
                if isinstance(node.body, list):
                    for statement in node.body:
                        self.visit(statement)
                self.in_loop, self.scope = parent, parent_scope

            visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = visit_Lambda = visit_scope

            def visit_loop(self, node):
                parent = self.in_loop
                self.in_loop = True
                for statement in node.body:
                    self.visit(statement)
                self.in_loop = parent
                for statement in node.orelse:
                    self.visit(statement)

            visit_For = visit_AsyncFor = visit_While = visit_loop

            def visit_Call(self, node):
                if self.in_loop:
                    spans[self.scope].append((node.lineno, node.end_lineno))
                self.generic_visit(node)

        Calls().visit(tree)
        return spans
    except (SyntaxError, ValueError, RecursionError):
        return {}


def _repository_root(git):
    root = git("rev-parse", "--show-toplevel")
    if root is None and git("rev-parse", "--is-bare-repository") == b"true\n":
        root = git("rev-parse", "--absolute-git-dir")
    if root is not None:
        try:
            return Path(os.fsdecode(root.rstrip(b"\r\n"))).resolve() == git.repo.resolve()
        except (OSError, ValueError):
            return False
    return False


def _overlap(hunk, span):
    first, count = hunk
    if count and span:
        start, end = max(first, span[0]), min(first + count - 1, span[1])
        if start <= end:
            return [start, end]
    return None


def _correlate_file(git, before, after, file, mappings):
    diff = _file_hunks(git, before, after, file)
    if diff is None:
        return
    old, new, hunks = diff
    old_ranges = _function_ranges(old, file, before, mappings)
    new_ranges = _function_ranges(new, file, after, mappings)
    loop_calls = _loop_call_spans(new) if file.endswith(".py") and any(
        item["sql_evidence"] for item in mappings
    ) else {}
    for item in mappings:
        function = item["function"]
        if not new_ranges.get(function):
            item = dict(
                item, frame_evidence=set(),
                sql_evidence=item["sql_evidence"] & item["operation_evidence"],
            )
            if not (item["subjects"] or item["operation_evidence"]):
                continue
        changed = []
        for old_hunk, new_hunk in hunks:
            old_lines = _overlap(old_hunk, old_ranges.get(function))
            new_lines = _overlap(new_hunk, new_ranges.get(function))
            if old_lines or new_lines:
                changed.append({"old": old_lines, "new": new_lines})
                if len(changed) == 16:
                    break
        if changed:
            loop_overlap = any(
                span["new"] and first <= span["new"][1] and last >= span["new"][0]
                for span in changed for first, last in loop_calls.get(function, ())
            )
            yield item, changed, loop_overlap


def correlate_code(
    config: dict, *, connect, service: str, start: datetime, end: datetime,
    observations: list[dict],
) -> list[dict]:
    """Return code/observation overlaps for a scoped batch of collected probes.

    Deployment records have no environment column. The configured environment
    must match the repository binding for this cluster/namespace/service. Callers
    must provide observations collected using the same scope when rows omit it.
    An observation's version, when supplied, must match the active deployment.

    Trace inputs are normalized trace_operation, stack_frame {file, function},
    and sql_call_counts {calls, requests, baseline_calls, baseline_requests}.
    Adapters must build the paired SQL cohorts for the same operation and scope.
    Revision inputs are revision_change {kind, key, before, after} and
    runtime_revisions {kind: {key: revision}}. The service's revisions mapping
    allowlists each kind/key and the observation subjects that can match it.
    A service binding may set runtime_metadata_env to the environment variable
    holding the absolute path to a trusted local JSON metadata file.
    """
    settings = config.get("code_correlation")
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        return []
    lookback = settings.get("lookback_seconds", 0)
    if type(lookback) is not int or not 0 <= lookback <= _MAX_LOOKBACK_SECONDS:
        return []
    # The lookback expands deployment selection only. Observations still belong
    # to the original window and to the deployment active when they occurred.
    try:
        deployment_start = start - timedelta(seconds=lookback)
    except OverflowError:
        return []
    scope = {key: config.get(key) for key in ("environment", "cluster_id", "namespace")}
    services = settings.get("services")
    binding = services.get(service) if isinstance(services, dict) else None
    if (not all(_identifier(value) for value in (*scope.values(), service))
        or not isinstance(binding, dict)
        or any(binding.get(key) != value for key, value in scope.items())
        or start.utcoffset() is None or end.utcoffset() is None
        or not start <= end <= start + MAX_WINDOW):
        return []
    if not isinstance(observations, list) or len(observations) > _MAX_OBSERVATIONS:
        return []
    rows = _observed(observations, scope, service, start, end)
    identity = {**scope, "service": service}
    rows = enrich_runtime_metadata(rows, binding, identity)
    results = _revision_overlaps(rows, binding, identity)
    if len(results) == _MAX_RESULTS:
        return results
    env = binding.get("repository_env")
    root = os.environ.get(env) if isinstance(env, str) and re.fullmatch(r"[A-Z_][A-Z0-9_]*", env) else None
    repo = Path(root) if root else None
    mappings = binding.get("functions")
    if (not rows or not isinstance(mappings, list) or not mappings
        or repo is None or not repo.is_absolute() or not repo.is_dir()):
        return results
    git = _GitBudget(repo)
    if not _repository_root(git):
        return results
    changes = _deployments(
        connect, (scope["cluster_id"], scope["namespace"], service), deployment_start, end,
    )
    if sum(at >= deployment_start for _, at, _, _ in changes) > _MAX_CHANGES:
        return results
    timestamps = Counter(at for _, at, _, _ in changes)
    files_checked = 0
    for index, (change_id, deployed_at, after, version) in enumerate(changes[1:], 1):
        if files_checked >= _MAX_FILES or git.exhausted:
            break
        previous_id, previous_at, before, _ = changes[index - 1]
        if (deployed_at < deployment_start
            or any(timestamps[at] != 1 for at in (previous_at, deployed_at))
            or before == after or not all(isinstance(sha, str) and FULL_SHA.fullmatch(sha)
                                         for sha in (before, after))):
            continue
        next_at = changes[index + 1][1] if index + 1 < len(changes) else None
        by_subject = defaultdict(set)
        active_rows = []
        for at, row in rows:
            observed_version = row.get("version")
            if (deployed_at <= at and (next_at is None or at < next_at)
                and (observed_version is None or observed_version == version)):
                by_subject[row["subject"]].add(row["evidence_id"])
                active_rows.append(row)
        if not by_subject or any(
            git("cat-file", "-t", sha) != b"commit\n" for sha in (before, after)
        ):
            continue
        by_file = defaultdict(list)
        for item in mappings[:32]:
            if not isinstance(item, dict):
                continue
            file, function, aliases = (item.get(key) for key in ("file", "function", "subjects"))
            if not (_path(file) and _identifier(function)):
                continue
            matches = sorted({
                alias for alias in aliases[:32] if _identifier(alias) and alias in by_subject
            }) if isinstance(aliases, list) else []
            operation_ids, frame_ids, sql_ids = set(), set(), set()
            for row in active_rows:
                operation, frame = _trace_matches(row, item)
                if operation:
                    operation_ids.add(row["evidence_id"])
                if frame:
                    frame_ids.add(row["evidence_id"])
                if ((operation or frame) and _identifier(row.get("trace_operation"))
                    and _increased_sql(row.get("sql_call_counts"))):
                    sql_ids.add(row["evidence_id"])
            if matches or operation_ids or frame_ids:
                by_file[file].append(dict(
                    item, subjects=matches, operation_evidence=operation_ids,
                    frame_evidence=frame_ids, sql_evidence=sql_ids,
                ))
        for file, entries in by_file.items():
            if files_checked >= _MAX_FILES or git.exhausted:
                return results
            files_checked += 1
            for item, changed, loop_overlap in _correlate_file(git, before, after, file, entries):
                subjects = item["subjects"]
                evidence = {key for subject in subjects for key in by_subject[subject]}
                trace_evidence = item["operation_evidence"] | item["frame_evidence"]
                sql_evidence = item["sql_evidence"] if loop_overlap else set()
                ids = sorted(sql_evidence)[:32]
                ids.extend(sorted(trace_evidence.difference(ids))[:32 - len(ids)])
                ids.extend(sorted(evidence.difference(ids))[:32 - len(ids)])
                kinds = [
                    label for label, keys in (
                        ("trace-operation", item["operation_evidence"]),
                        ("stack-frame", item["frame_evidence"]),
                    ) if keys.intersection(ids)
                ]
                results.append({
                    **identity, "change_id": change_id,
                    "previous_change_id": previous_id, "deployed_at": deployed_at.isoformat(),
                    "before_sha": before, "after_sha": after, "file": file,
                    "function": item["function"], "subjects": subjects,
                    "changed_lines": changed, "evidence_ids": ids,
                    "assessment": "code-observation-overlap",
                    **({"runtime_matches": kinds} if kinds else {}),
                    **({
                        "hypothesis": "n-plus-one-loop",
                        "sql_evidence_ids": sorted(sql_evidence)[:32],
                    } if sql_evidence else {}),
                })
                if len(results) == _MAX_RESULTS:
                    return results
    return results
