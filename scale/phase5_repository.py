"""Read-only CPython repository diagnostic. Never extract, import or run corpus code."""

from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
from random import Random
import re
import stat
from statistics import median
from time import perf_counter_ns
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from toolplan import Authorization, Limits, PageLimits, Toolplan, ToolplanError
from toolplan.tokens import ENCODING_NAME, replay
from .phase4_cost import page_waves
from .provenance import fingerprint, sha
from .token_cache import prepare


REVISION = "2dc476bcb9142cd25d7e1d52392b73a3dcdf1756"
ARCHIVE_SHA256 = "617a19167018a2ae6ecad38c8ebbba8a65ea2275cf1ff7b0aab02b98bd1a55ec"
QUERIES = ("PyLong_FromLong", "PyObject_CallNoArgs", "PyUnstable_Long_IsCompact",
           "toolplan_missing_40101")
SUFFIXES = (".py", ".pyi", ".c", ".h")
IGNORED = {".git", ".venv", "__pycache__", "build", "vendor"}
ARMS = ("scan", "indexed")
PAGES = PageLimits(max_items=32, max_bytes=4096)
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,127}")


@dataclass(frozen=True, slots=True)
class Snapshot:
    files: tuple[tuple[str, bytes], ...]
    revision: str


def load_snapshot(z: ZipFile, root: str):
    """Admit bytes only from regular source entries under one root. No link traversal."""
    files = {}
    counts = Counter()
    for member in z.infolist():
        parts = member.filename.rstrip("/").split("/")
        if (parts[0] != root or member.orig_filename != member.filename
                or "\\" in member.filename or ":" in member.filename
                or any(p in {"", ".", ".."} for p in parts)):
            raise ValueError("Invalid snapshot path")
        path = "/".join(parts[1:])
        mode = member.external_attr >> 16
        if stat.S_ISLNK(mode):
            counts["symlink"] += 1
        elif member.is_dir():
            counts["directory"] += 1
        elif stat.S_IFMT(mode) not in (0, stat.S_IFREG):
            counts["special"] += 1
        elif IGNORED.intersection(parts[1:-1]):
            counts["ignored"] += 1
        elif not path.endswith(SUFFIXES):
            counts["non_source"] += 1
        else:
            if path in files:
                raise ValueError("Duplicate source path")
            files[path] = z.read(member)
            counts["source"] += 1
    if not files:
        raise ValueError("No permitted sources")
    snapshot = Snapshot(tuple(sorted(files.items())), fingerprint({p: sha(b) for p, b in files.items()}))
    return snapshot, dict(counts)


def pinned(archive: Path):
    # Check and read the same descriptor. No filesystem traversal or archive extraction.
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != ARCHIVE_SHA256:
            raise ValueError("Expected the pinned CPython ZIP")
        stream.seek(0)
        with ZipFile(stream) as z:
            if len(z.infolist()) != 5076 or z.comment not in (b"", REVISION.encode()):
                raise ValueError("Wrong CPython inventory or revision")
            return load_snapshot(z, "cpython-" + REVISION)


def exhaustive(files, symbol):
    """Direct scanner. Prefilter files by literal bytes, then check every candidate line."""
    needle = symbol.encode("ascii")
    pattern = re.compile(rb"\b" + re.escape(needle) + rb"\b")
    return [[path, line] for path, blob in files if needle in blob
            for line, data in enumerate(blob.split(b"\n"), 1) if pattern.search(data)]


def oracle(files, symbol):
    """Independent literal byte offsets, explicit ASCII boundaries and LF counts."""
    def word(b):
        return b == 95 or 48 <= b <= 57 or 65 <= b <= 90 or 97 <= b <= 122

    needle = symbol.encode("ascii")
    hits = []
    for path, blob in files:
        start = 0
        line = 1
        last = 0
        while (pos := blob.find(needle, start)) >= 0:
            line += blob.count(b"\n", start, pos)
            start = pos + len(needle)
            if (line != last and (not pos or not word(blob[pos - 1]))
                    and (start == len(blob) or not word(blob[start]))):
                hits.append([path, line])
                last = line
    return hits


class Index:
    """Post each ASCII identifier once per line using a packed (file number, LF line)."""

    def __init__(self, snapshot):
        self.revision = snapshot.revision
        postings = defaultdict(lambda: array("Q"))
        words = re.compile(rb"[a-zA-Z_0-9]+").findall
        for i, (_, blob) in enumerate(snapshot.files):
            for number, line in enumerate(blob.split(b"\n"), 1):
                location = (i << 32) | number
                for word in words(line):
                    if len(word) <= 128 and not 48 <= word[0] <= 57:
                        row = postings[word]
                        if not row or row[-1] != location:
                            row.append(location)
        self.postings = postings

    def lookup(self, snapshot, symbol):
        if self.revision != snapshot.revision:
            raise ValueError("Stale repository index")
        row = self.postings.get(symbol.encode("ascii"), ())
        return [[snapshot.files[n >> 32][0], n & 0xffffffff] for n in row]


def session(snapshot, index=None, *, pages=PAGES, revision=None):
    """Both arms expose exactly the same one-tool interface and authorization."""
    if index is not None and index.revision != snapshot.revision:
        raise ValueError("Stale repository index")

    def allowed(_, name, args):
        return name == "search" and bool(IDENTIFIER.fullmatch(args["symbol"]))

    async def search(symbol: str) -> list[list]:
        if index is None:
            return exhaustive(snapshot.files, symbol)
        return index.lookup(snapshot, symbol)

    auth = Authorization("fixture", {"search"}, "repository", snapshot.revision, allowed)
    app = Toolplan(authorization=auth, limits=Limits(max_attempts=1))
    app.register(search, read_only=True)
    return app.session("search", pages=pages, revision=revision)


def overlay(path):
    """A disposable ZIP isolates rename and visibility semantics from the timed corpus."""
    data = BytesIO()
    with ZipFile(data, "w") as z:
        z.writestr(f"repo/{path}", b"alias\nmarker marker\nmarker_suffix\n")
        z.writestr("repo/generated/table.h", b"marker\n")
        z.writestr("repo/build/omitted.py", b"marker\n")
        link = ZipInfo("repo/src/alias.py")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(link, "../build/omitted.py")
    with ZipFile(data) as z:
        return load_snapshot(z, "repo")


async def edge_cases():
    old, counts = overlay("src/before.py")
    new, after = overlay("src/after.py")
    if counts != after or counts != {"source": 2, "ignored": 1, "symlink": 1}:
        raise AssertionError("Unexpected archive visibility")
    index = Index(old)
    before = [["generated/table.h", 1], ["src/before.py", 2]]
    expected = [["generated/table.h", 1], ["src/after.py", 2]]
    if index.lookup(old, "marker") != before or oracle(new.files, "marker") != expected:
        raise AssertionError("Incorrect line or path rules")
    revision = old.revision
    async with session(old, index, pages=PageLimits(max_items=1), revision=lambda: revision) as task:
        page = await task.call("search", symbol="marker")
        revision = new.revision
        try:
            task.page(page["next"])
        except ToolplanError as exc:
            if exc.code != "access_denied":
                raise
        else:
            raise AssertionError("A stale continuation was accepted")
    try:
        session(new, index)
    except ValueError as exc:
        if str(exc) != "Stale repository index":
            raise
    else:
        raise AssertionError("Stale index accepted")
    async with session(new, Index(new)) as fresh:
        answer = await fresh.call("search", symbol="marker")
        if answer["value"] != expected or answer["truncated"]:
            raise AssertionError("Renamed path did not replace old path")
    return {"members": counts, "before": before, "after": expected, "stale_index_rejected": True,
            "stale_handle_rejected": True, "old_revision": old.revision, "new_revision": new.revision}


def schedule():
    rng = Random(40102)
    return {symbol: [rng.sample(ARMS, 2) for _ in range(6)] for symbol in QUERIES}


def check(task, pages, expected):
    rows = []
    for i, page in enumerate(pages):
        if (page["source"] != task.tag + ".0" or page.get("start", 0) != len(rows)
                or page.get("total", len(page["value"])) != len(expected)
                or bool(page.get("next")) != (i + 1 != len(pages))
                or page["truncated"] != (i + 1 != len(pages))
                or len(page["value"]) > PAGES.max_items
                or len(json.dumps(page)) > PAGES.max_bytes):
            raise AssertionError("Repository page exceeded scope or omitted coverage")
        rows.extend(page["value"])
    report = task.last_report
    if rows != expected or report.attempts != 1 or report.outcomes != ("completed",):
        raise AssertionError("Repository result or provider attempts disagree with oracle")
    return {"provider_attempts": report.attempts, "provider_bytes": report.returned_bytes,
            "page_rows": [len(p["value"]) for p in pages],
            "page_bytes": [len(json.dumps(p, ensure_ascii=False, separators=(",", ":")).encode())
                           for p in pages]}


async def measure(snapshot, index, orders, answers, progress=None):
    cases = {}
    async with session(snapshot) as scan, session(snapshot, index) as indexed:
        arms = {"scan": scan, "indexed": indexed}
        catalog = scan.tools("direct", paging=True)
        if catalog != indexed.tools("direct", paging=True):
            raise AssertionError("Mismatched catalog")
        for symbol, blocks in orders.items():
            expected = answers[symbol]
            args = {"symbol": symbol}
            prompt = f"Find all lines containing the exact ASCII identifier {symbol}. Return sorted [path,line] pairs."
            samples = {arm: [] for arm in ARMS}
            case = cases[symbol] = {"prompt": prompt, "answer": expected, "hits": len(expected)}
            if progress:
                progress({"schedule": orders, "cases": cases, "active": symbol, "partial_ns": samples})
            for order in blocks:
                for arm in order:
                    task = arms[arm]
                    start = perf_counter_ns()
                    pages = [await task.call("search", **args)]
                    while pages[-1]["truncated"]:
                        pages.append(task.page(pages[-1]["next"]))
                    samples[arm].append(perf_counter_ns() - start)
                    work = check(task, pages, expected)
                    if case.setdefault("work", work) != work:
                        raise AssertionError("Different work across repository controls")
                    waves = page_waves("search", args, pages)
                    if case.setdefault("waves", waves) != waves:
                        raise AssertionError("Repository transcripts differ")
            case["warmup_ns"] = {arm: times.pop(0) for arm, times in samples.items()}
            case["paired_ns"] = samples
            case["median_ns"] = {arm: median(times) for arm, times in samples.items()}
    # Keep tokenization outside every timed block. Charge actual catalog and all page turns.
    with patch.dict(os.environ, TIKTOKEN_CACHE_DIR=str(prepare())), patch(
            "tiktoken.load.read_file", side_effect=RuntimeError("Offline tokenizer cache miss")):
        for case in cases.values():
            case["replay"] = replay(case["prompt"], catalog, case["waves"], case["answer"])
    return cases, catalog


async def capture(archive: Path, *, progress=None):
    orders = schedule()
    edge = await edge_cases()
    start = perf_counter_ns()
    snapshot, counts = pinned(archive)
    load_ns = perf_counter_ns() - start
    expected = {term: oracle(snapshot.files, term) for term in QUERIES}
    start = perf_counter_ns()
    index = Index(snapshot)
    build_ns = perf_counter_ns() - start
    cases, catalog = await measure(snapshot, index, orders, expected, progress)
    return {
        "repository": "https://github.com/python/cpython", "revision": REVISION,
        "archive_sha256": ARCHIVE_SHA256, "permitted_sha256": snapshot.revision,
        "members": counts, "source_bytes": sum(len(b) for _, b in snapshot.files),
        "suffixes": list(SUFFIXES), "ignored_directories": sorted(IGNORED),
        "load_ns": load_ns, "build_ns": build_ns, "indexed_identifiers": len(index.postings),
        "posting_bytes": sum(len(row) * row.itemsize for row in index.postings.values()),
        "edge_cases": edge, "schedule": orders, "encoding": ENCODING_NAME, "catalog": catalog,
        "cases": cases,
        "timing": "Warm in-memory direct ToolSession.call plus all continuations. "
                  "Same approved snapshot. One warm pair then five measured pairs. "
                  "Loading, index build, oracle checks and tokenizer replay outside query timings.",
        "tokens": "One matching fresh transcript per query for both arms. Includes every catalog, "
                  "action, tool page and full answer. Seeded opaque substitutes. No model calls.",
    }
