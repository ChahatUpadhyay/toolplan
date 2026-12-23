"""Verify v3 independently of the current runtime, using only local evidence."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from .baseline_metrics import scorecard

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "evidence" / "v3"
REVISION = "9007920c0c7320638e9542e2dfecb8a904a1aea9"
MANIFEST_SHA256 = "1b007ec8e75c18f79a8bd574cb2a6836ead8660b45351b1747c94112dd53d09f"


def checked_bytes(data, expected, name):
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"v3 integrity mismatch: {name}")
    return data


def manifest():
    raw = (BUNDLE / "manifest.json").read_bytes()
    pin = json.loads(checked_bytes(raw, MANIFEST_SHA256, "manifest.json"))
    if pin["revision"] != REVISION:
        raise ValueError("Incorrect baseline revision")
    return pin


def verify_mirror():
    """Check the published samples in this checkout without trusting its runtime."""
    files = manifest()["files"]
    for prefix in ("scale/results/", "results/"):
        expected = {name for name in files if name.startswith(prefix)}
        local = {f.relative_to(ROOT).as_posix() for f in (ROOT / prefix).rglob("*") if f.is_file()}
        if local != expected:
            raise ValueError(f"v3 evidence inventory differs in {prefix}: {sorted(local ^ expected)}")
        for name in expected:
            checked_bytes((ROOT / name).read_bytes(), files[name], name)


def unpack(archive, dest):
    """Materialize only pinned file names and bytes, before running any archived code."""
    pin = manifest()
    expected = pin["files"]
    with zipfile.ZipFile(archive) as src:
        names = [i.filename for i in src.infolist() if not i.is_dir()]
        if src.comment != REVISION.encode() or sorted(names) != sorted(expected):
            raise ValueError("Wrong v3 archive revision or file inventory")
        for name, digest in expected.items():
            data = checked_bytes(src.read(name), digest, name)
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    saved = checked_bytes((BUNDLE / "scorecard.json").read_bytes(),
                          pin["scorecard_sha256"], "scorecard.json")
    if scorecard(dest / "scale/results") != json.loads(saved):
        raise ValueError("Scorecard does not match archived observations")
    return len(expected)


def verify(*, archive=None, db=None, proof=False, tests=False):
    """Use a clean subprocess in the verified tree. Never import candidate tools here."""
    with tempfile.TemporaryDirectory(prefix="toolplan-v3-") as tmp:
        root = Path(tmp) / "src"
        archive = archive or os.environ.get("TOOLPLAN_V3_ARCHIVE")
        if archive is None:
            archive = Path(tmp) / "source.zip"
            try:
                subprocess.run(["git", "--no-replace-objects", "archive", "--format=zip",
                                f"--output={archive}", REVISION], cwd=ROOT, check=True,
                               env=dict(os.environ, GIT_NO_LAZY_FETCH="1"))
            except (OSError, subprocess.CalledProcessError) as exc:
                raise RuntimeError("Need local v3 history or --archive from git archive --format=zip "
                                   + REVISION) from exc
        count = unpack(archive, root)
        print(f"Pinned v3 {REVISION}: {count} files, live token and tool scorecard verified.",
              flush=True)
        # Ignore PYTHONPATH, user site packages, optimization flags and stale bytecode.
        env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        env.pop("PYTEST_ADDOPTS", None)

        def run(*args):
            subprocess.run([sys.executable, "-E", "-s", "-B", "-m", *args],
                           cwd=root, env=env, check=True)

        if db is None:
            run("scale.audit", "--summary-only")
        else:
            run("scale.audit", "--db", str(Path(db).resolve(strict=True)))
        if proof:
            run("scale.proof")
        if tests:
            from .token_cache import prepare
            env["TIKTOKEN_CACHE_DIR"] = str(prepare())
            run("pytest", "-q", "-p", "no:cacheprovider")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Local git archive --format=zip of v3")
    parser.add_argument("--db", type=Path, help="Recompute source truth from an existing read-only DB")
    parser.add_argument("--proof", action="store_true", help="Run the historical five-route proof")
    parser.add_argument("--tests", action="store_true", help="Run the original tests with a verified cache")
    try:
        verify(**vars(parser.parse_args()))
    except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
