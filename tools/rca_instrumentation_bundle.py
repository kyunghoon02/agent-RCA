"""Inspect approved offline instrumentation ZIPs without running their contents."""

import io
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
import stat
import zipfile


MAX_ARCHIVE = 128 * 1024 * 1024
MAX_FILE = 32 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_ENTRIES = 10000
BUNDLE = "offline"
METADATA = "bundle.json"
PYTHON_ENTRY = "opentelemetry/instrumentation/auto_instrumentation/__init__.py"
NODE_PACKAGE = "node_modules/@opentelemetry/auto-instrumentations-node/"


def safe_name(name):
    """Validate a path relative to the root of the bundle."""
    parts = name.split("/")
    return (
        len(name) <= 240 and len(parts) <= 32
        and all(
            part not in (".", "..")
            and re.fullmatch(r"[@A-Za-z0-9_.+~-]{1,120}", part)
            and not part.endswith(".")
            and not PureWindowsPath(part).is_reserved()
            for part in parts
        )
    )


def files_in_archive(archive, runtime):
    entries = archive.infolist()
    if len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > MAX_TOTAL:
        raise ValueError("Archive exceeds the permitted size")
    names = {}
    seen = {}
    for entry in entries:
        name = entry.orig_filename.removesuffix("/")
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if (not safe_name(name) or entry.flag_bits & 1
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or kind not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG)
                or entry.external_attr & 0x400
                or entry.file_size > MAX_FILE
                or (entry.is_dir() and entry.file_size)):
            raise ValueError("Unsafe archive entry")
        for path in (PurePosixPath(name), *PurePosixPath(name).parents):
            spelling = path.as_posix()
            if seen.setdefault(spelling.lower(), spelling) != spelling:
                raise ValueError("Conflicting archive paths")
        if name in names:
            raise ValueError("Duplicate archive entry")
        names[name] = entry

    files = {name: entry for name, entry in names.items() if not entry.is_dir()}
    for name in names:
        if any(parent.as_posix() in files for parent in PurePosixPath(name).parents):
            raise ValueError("Archive file used as a directory")
    metadata = files.pop(METADATA, None)
    if metadata is None or metadata.file_size > 4096:
        raise ValueError("Missing bundle manifest")
    data = json.loads(archive.read(metadata))
    if not isinstance(data, dict) or data != {
        "version": 1, "runtime": runtime, "entry": data.get("entry")
    }:
        raise ValueError("Invalid bundle manifest")
    entry = data["entry"]
    if not isinstance(entry, str) or entry not in files:
        raise ValueError("Missing instrumentation entry")
    if runtime == "python":
        if entry != PYTHON_ENTRY or any(
            name.lower().endswith((".so", ".pyd", ".dll", ".dylib", ".pth", ".pyc", ".pyo"))
            or name.lower() in ("sitecustomize.py", "usercustomize.py")
            for name in files
        ):
            raise ValueError("Expected a pure Python target tree")
    elif not (
        entry.startswith(NODE_PACKAGE)
        and entry.endswith((".js", ".cjs"))
        and all(name.startswith("node_modules/") for name in files)
    ):
        raise ValueError("Expected a Node register in node_modules")
    return entry, files


def open_archive(payload):
    return zipfile.ZipFile(io.BytesIO(payload))
