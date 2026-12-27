"""Verify o200k_base locally and print the directory to use as TIKTOKEN_CACHE_DIR.

Run python -m scale.token_cache [--download] [--pytest -q] from a checkout.
Download is opt-in. The cache contains data only and stays outside Git.
"""

import argparse
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, gettempdir
from urllib.request import urlopen


# Pinned by tiktoken 0.14.0 in tiktoken_ext.openai_public.o200k_base.
URL = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
SHA256 = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
SIZE = 3_613_922
# tiktoken.load.read_file_cached uses SHA-1 only for the filename.
KEY = hashlib.sha1(URL.encode(), usedforsecurity=False).hexdigest()
DEFAULT_DIR = Path(".scratch/tokenizer")


def _source():
    for name in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"):
        if name in os.environ:
            return Path(os.environ[name]) if os.environ[name] else None
    return Path(gettempdir()) / "data-gym-cache"


def _verified(data):
    return len(data) == SIZE and hashlib.sha256(data).hexdigest() == SHA256


def prepare(cache_dir=DEFAULT_DIR, *, download=False) -> Path:
    """Return an absolute cache path. Never import or run the auto-fetching loader."""
    root = Path(cache_dir).resolve()
    target = root / KEY
    source = _source()
    for directory in (root, source):
        if directory is None or not (directory / KEY).is_file():
            continue
        with (directory / KEY).open("rb") as f:
            data = f.read(SIZE + 1)
        if _verified(data):
            if directory == root:
                return root
            break
        if not download:
            raise ValueError(f"Invalid o200k_base SHA-256 in {directory}. "
                             "Use --download to repair the project cache.")
    else:
        if not download:
            raise ValueError("Missing o200k_base. Supply a verified TIKTOKEN_CACHE_DIR "
                             "or run python -m scale.token_cache --download once online.")
        with urlopen(URL, timeout=30) as response:
            data = response.read(SIZE + 1)
        if not _verified(data):
            raise ValueError("Downloaded o200k_base failed SHA-256 verification")

    root.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(dir=root, delete=False)
    try:
        with temp:
            temp.write(data)
        Path(temp.name).replace(target)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return root


@contextmanager
def use_verified_cache():
    """Temporarily point tiktoken at verified bytes without rewriting the host environment.

    On Windows resetting all of os.environ can discard unrelated empty variables,
    including a Git configuration value needed for provenance checks.
    """
    key = "TIKTOKEN_CACHE_DIR"
    original = os.environ.get(key)
    cache = prepare()
    os.environ[key] = str(cache)
    try:
        yield cache
    finally:
        if original is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = original


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_DIR,
                        help="target directory (default .scratch/tokenizer)")
    parser.add_argument("--download", action="store_true",
                        help="permit one public download if local verification fails")
    parser.add_argument("--pytest", nargs=argparse.REMAINDER, metavar="ARG",
                        help="run pytest after verification, passing all remaining arguments")
    args = parser.parse_args(argv)
    try:
        root = prepare(args.cache_dir, download=args.download)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.pytest is None:
        print(root)
        return 0

    from unittest.mock import patch

    import pytest

    # Prevent silent network fallback if the file disappears or the encoding changes.
    with patch.dict(os.environ, TIKTOKEN_CACHE_DIR=str(root)), patch(
        "tiktoken.load.read_file", side_effect=RuntimeError("Offline tokenizer cache miss")
    ):
        return pytest.main(args.pytest)


if __name__ == "__main__":
    raise SystemExit(main())
