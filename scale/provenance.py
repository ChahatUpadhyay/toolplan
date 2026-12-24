"""Keep candidate captures separate from the published v3 evidence."""

import hashlib
import json
import platform
import subprocess
from importlib.metadata import version
from pathlib import Path

from .baseline import ROOT, checked_bytes, manifest

PUBLISHED = ROOT / "scale/results"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def snapshot():
    """Use actual file bytes too, since a Git revision alone misses local edits."""
    try:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                       stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        head = None
    paths = [ROOT / name for name in ("requirements.lock", "requirements.txt", "docs/EVALUATION.md")]
    for directory in ("toolplan", "scale"):
        paths.extend((ROOT / directory).rglob("*.py"))
    paths.extend((ROOT / "toolplan/schemas").glob("*.json"))
    paths.extend((ROOT / "examples").glob("*.json"))
    if (ROOT / "pyproject.toml").exists():
        paths.append(ROOT / "pyproject.toml")
    files = {p.relative_to(ROOT).as_posix(): sha(p.read_bytes()) for p in sorted(paths)}
    return {
        "format": "toolplan-candidate-1", "head": head, "files": files,
        "python": platform.python_version(), "platform": platform.system(),
        "packages": {pkg: version(pkg) for pkg in ("mcp", "duckdb", "tiktoken")},
    }


def candidate_dir(folder):
    folder = folder.resolve()
    for protected in (PUBLISHED, ROOT / "results", ROOT / "evidence"):
        if folder.is_relative_to(protected.resolve()):
            raise ValueError("Published evidence is read-only. Use a fresh output directory.")
    return folder


def fingerprint(source):
    return sha(json.dumps(source, sort_keys=True, separators=(",", ":")).encode())


def check_capture(folder):
    """Validate the complete inventory, including new or removed Python modules."""
    folder = candidate_dir(folder)
    recorded = json.loads((folder / "runtime.json").read_bytes())
    current = snapshot()
    if recorded != current:
        raise ValueError("Candidate source or environment mismatch. Use a new run directory.")
    key = fingerprint(recorded)
    for pattern in ("bench-*.json", "live-*.json", "attempts/*.json"):
        for path in folder.glob(pattern):
            if json.loads(path.read_bytes()).get("source_id") != key:
                raise ValueError(f"Unbound or mixed candidate evidence: {path.name}")
    source_name = "scale/results/sources.json"
    checked_bytes((folder / "sources.json").read_bytes(), manifest()["files"][source_name],
                  source_name)
    return key


def start_capture(folder):
    """Called before measurement. Refuse to retrospectively label prior results."""
    folder = candidate_dir(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "runtime.json").exists():
        return check_capture(folder)
    if any(folder.iterdir()):
        raise ValueError("A new capture needs an empty directory")
    name = "scale/results/sources.json"
    data = checked_bytes((ROOT / name).read_bytes(), manifest()["files"][name], name)
    current = snapshot()
    with (folder / "runtime.json").open("x", encoding="utf-8", newline="\n") as out:
        json.dump(current, out, sort_keys=True, indent=2)
        out.write("\n")
    with (folder / "sources.json").open("xb") as out:
        out.write(data)
    return fingerprint(current)
