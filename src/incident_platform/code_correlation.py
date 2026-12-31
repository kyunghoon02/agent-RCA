"""Correlate scoped observations with changed functions in a local Git repository."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .deployment_changes import MAX_WINDOW
from .errors import ContractViolation
from .evidence import parse_time
from .postgresql import _connection

_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+<>-]{0,254}")
_SHA = re.compile(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}")
_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_MAX_BLOB = 256 * 1024
_MAX_CHANGES = 16
_MAX_RESULTS = 32
_MAX_LOOKBACK_SECONDS = 24 * 60 * 60
_MAX_GIT_SECONDS = 30
_MAX_GIT_CALLS = 128
_MAX_FILES = 16


def _identifier(value):
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value)


class _GitBudget:
    def __init__(self, repo):
        self.repo = repo
        self.deadline = time.monotonic() + _MAX_GIT_SECONDS
        self.calls = 0
        # Keep Git in the configured repository and prevent promisor fetches.
        self.env = {key: value for key, value in os.environ.items()
                    if not key.upper().startswith("GIT_")}
        self.env.update(
            GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0",
            GIT_NO_REPLACE_OBJECTS="1", GIT_LITERAL_PATHSPECS="1",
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
                ["git", "-C", str(self.repo), *args], capture_output=True, env=self.env,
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
    for item in observations:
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
            rows.append((at, subject, evidence_id, item.get("version")))
    return rows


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
    for item in mappings:
        function = item["function"]
        changed = []
        for old_hunk, new_hunk in hunks:
            old_lines = _overlap(old_hunk, old_ranges.get(function))
            new_lines = _overlap(new_hunk, new_ranges.get(function))
            if old_lines or new_lines:
                changed.append({"old": old_lines, "new": new_lines})
                if len(changed) == 16:
                    break
        if changed:
            yield item, changed


def correlate_code(
    config: dict, *, connect, service: str, start: datetime, end: datetime,
    observations: list[dict],
) -> list[dict]:
    """Return code/observation overlaps for a scoped batch of collected probes.

    Deployment records have no environment column. The configured environment
    must match the repository binding for this cluster/namespace/service. Callers
    must provide observations collected using the same scope when rows omit it.
    An observation's version, when supplied, must match the active deployment.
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
    env = binding.get("repository_env")
    root = os.environ.get(env) if isinstance(env, str) and re.fullmatch(r"[A-Z_][A-Z0-9_]*", env) else None
    repo = Path(root) if root else None
    if repo is None or not repo.is_absolute() or not repo.is_dir():
        return []
    rows = _observed(observations, scope, service, start, end)
    mappings = binding.get("functions")
    if not rows or not isinstance(mappings, list):
        return []
    git = _GitBudget(repo)
    if not _repository_root(git):
        return []
    changes = _deployments(
        connect, (scope["cluster_id"], scope["namespace"], service), deployment_start, end,
    )
    if sum(at >= deployment_start for _, at, _, _ in changes) > _MAX_CHANGES:
        return []
    timestamps = Counter(at for _, at, _, _ in changes)
    results = []
    files_checked = 0
    for index, (change_id, deployed_at, after, version) in enumerate(changes[1:], 1):
        if files_checked >= _MAX_FILES or git.exhausted:
            break
        previous_id, previous_at, before, _ = changes[index - 1]
        if (deployed_at < deployment_start
            or any(timestamps[at] != 1 for at in (previous_at, deployed_at))
            or before == after or not all(isinstance(sha, str) and _SHA.fullmatch(sha)
                                         for sha in (before, after))):
            continue
        next_at = changes[index + 1][1] if index + 1 < len(changes) else None
        by_subject = defaultdict(set)
        for at, subject, evidence_id, observed_version in rows:
            if (deployed_at <= at and (next_at is None or at < next_at)
                and (observed_version is None or observed_version == version)):
                by_subject[subject].add(evidence_id)
        if not by_subject or any(
            git("cat-file", "-t", sha) != b"commit\n" for sha in (before, after)
        ):
            continue
        by_file = defaultdict(list)
        for item in mappings[:32]:
            if not isinstance(item, dict):
                continue
            file, function, aliases = (item.get(key) for key in ("file", "function", "subjects"))
            if (isinstance(file, str) and len(file) <= 255 and _PATH.fullmatch(file)
                and not {".", "..", ".git"}.intersection(file.lower().split("/"))
                and _identifier(function) and isinstance(aliases, list)):
                matches = [alias for alias in aliases[:32] if _identifier(alias) and alias in by_subject]
                if matches:
                    by_file[file].append(dict(item, subjects=sorted(set(matches))))
        for file, entries in by_file.items():
            if files_checked >= _MAX_FILES or git.exhausted:
                return results
            files_checked += 1
            for item, changed in _correlate_file(git, before, after, file, entries):
                subjects = item["subjects"]
                evidence = sorted({key for subject in subjects for key in by_subject[subject]})
                results.append({
                    **scope, "service": service, "change_id": change_id,
                    "previous_change_id": previous_id, "deployed_at": deployed_at.isoformat(),
                    "before_sha": before, "after_sha": after, "file": file,
                    "function": item["function"], "subjects": subjects,
                    "changed_lines": changed, "evidence_ids": evidence[:32],
                    "assessment": "code-observation-overlap",
                })
                if len(results) == _MAX_RESULTS:
                    return results
    return results
