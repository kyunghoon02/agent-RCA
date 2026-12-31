"""Bounded, read-only metadata from an operator-selected local Git checkout."""

import re
from pathlib import Path

FULL_SHA = re.compile(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}")
_PUBLIC_ORIGIN = re.compile(
    rb"(?:(?:https?|ssh)://(?:[^@/\s]+@)?|git@)"
    rb"(github\.com|gitlab\.com)[/:][^\s]+",
    re.IGNORECASE,
)


def local_commit_metadata(repo: Path, revisions: list[str]) -> dict | None:
    """Report which full commit IDs are present without returning URLs or commit text."""
    from .code_correlation import _GitBudget, _repository_root

    if (
        not 1 <= len(revisions) <= 16
        or any(not isinstance(sha, str) or not FULL_SHA.fullmatch(sha) for sha in revisions)
        or not repo.is_absolute()
        or not repo.is_dir()
    ):
        return None
    git = _GitBudget(repo)
    if not _repository_root(git):
        return None
    origin = git("config", "--local", "--get-all", "remote.origin.url")
    match = _PUBLIC_ORIGIN.fullmatch(origin.rstrip(b"\r\n")) if origin and len(origin) <= 4096 else None
    return {
        "provider": match[1].decode("ascii").lower().split(".")[0] if match else "local",
        "commits": [
            {"sha": sha, "available": git("cat-file", "-t", sha) == b"commit\n"}
            for sha in dict.fromkeys(revision.lower() for revision in revisions)
        ],
    }
