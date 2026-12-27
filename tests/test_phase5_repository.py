"""Exercise all search paths with tiny synthetic snapshots only."""

import asyncio
from io import BytesIO
import json
from random import Random
from statistics import median
from zipfile import ZipFile

import pytest

from scale import phase5_repository as repo
from toolplan import ToolplanError
from toolplan.tokens import replay


def snapshot(paths):
    stream = BytesIO()
    with ZipFile(stream, "w") as z:
        for name, blob in paths.items():
            z.writestr("src/" + name, blob)
    with ZipFile(stream) as z:
        return repo.load_snapshot(z, "src")


def test_pin_rejects_a_different_archive_before_reading_paths(tmp_path):
    path = tmp_path / "bad.zip"
    path.write_bytes(b"not an archive")
    with pytest.raises(ValueError, match="pinned CPython"):
        repo.pinned(path)


@pytest.mark.parametrize("path", ["../bad.c", "a/../x.py", "/escape.c", "bad:C.h"])
def test_invalid_paths_refused(path):
    with pytest.raises(ValueError, match="snapshot path"):
        snapshot({path: b"line"})


def test_raw_backslash_refused_even_when_zipfile_normalizes_it():
    stream = BytesIO()
    with ZipFile(stream, "w") as z:
        z.writestr("src/x_bad.py", b"item")
    raw = stream.getvalue().replace(b"x_bad.py", b"x\\bad.py")
    with ZipFile(BytesIO(raw)) as z, pytest.raises(ValueError, match="snapshot path"):
        repo.load_snapshot(z, "src")


def test_ascii_identifier_boundary_dedup_order_and_visibility():
    files = {
        "generated/table.h": b"item item\r\nITEM\nxitem\nitem2\n_item\nitem.\n",
        "other.c": b"\xffitem\x00\n9item\n\x7fitem \xff",
        "main.py": b"item_\nitem",
        "main.pyi": b"# item",
        "readme.md": b"item",
        **{f"dir/{name}/ignored.c": b"item" for name in repo.IGNORED},
    }
    data, counts = snapshot(files)
    assert counts == {"source": 4, "ignored": len(repo.IGNORED), "non_source": 1}
    expected = [["generated/table.h", 1], ["generated/table.h", 6], ["main.py", 2],
                ["main.pyi", 1], ["other.c", 1], ["other.c", 3]]
    index = repo.Index(data)
    for term, hits in [("item", expected), ("ITEM", [["generated/table.h", 2]]), ("none", [])]:
        assert repo.oracle(data.files, term) == repo.exhaustive(data.files, term) == hits
        assert index.lookup(data, term) == hits
    reordered, _ = snapshot(dict(reversed(files.items())))
    assert reordered.revision == data.revision
    edited, _ = snapshot({**files, "main.py": b""})
    with pytest.raises(ValueError, match="Stale"):
        index.lookup(edited, "item")


def test_zip_symlinks_ignored_and_index_and_handles_rejected_after_rename():
    result = asyncio.run(repo.edge_cases())
    assert result["members"]["symlink"] == 1
    assert result["old_revision"] != result["new_revision"]
    assert result["after"] == [["generated/table.h", 1], ["src/after.py", 2]]
    assert result["stale_handle_rejected"] and result["stale_index_rejected"]


def test_grant_accepts_only_identifiers_and_does_not_dispatch_malformed_access():
    async def exercise():
        data, _ = snapshot({"source.py": b"allowed"})
        async with repo.session(data, repo.Index(data)) as task:
            for value in ("../file", ".", "x+", "1x", "x" * 129, "x\n"):
                with pytest.raises(ToolplanError) as denied:
                    await task.call("search", symbol=value)
                assert denied.value.code == "access_denied" and denied.value.report.attempts == 0
            page = await task.call("search", symbol="allowed")
            assert page["value"] == [["source.py", 1]]

    asyncio.run(exercise())


def test_single_frozen_schedule_and_shared_transcript(monkeypatch, tmp_path):
    data, counts = snapshot({"a.py": b"PyLong_FromLong + PyLong_FromLong\n" * 67,
                             "b.h": b"# private-content\nPyObject_CallNoArgs\nPyUnstable_Long_IsCompact\n"})
    monkeypatch.setattr(repo, "pinned", lambda _: (data, counts))
    result = asyncio.run(repo.capture(tmp_path / "not-read.zip"))
    assert "private-content" not in json.dumps(result)
    rng = Random(40102)
    for term in repo.QUERIES:
        assert result["schedule"][term] == [rng.sample(repo.ARMS, 2) for _ in range(6)]
        case = result["cases"][term]
        assert case["work"]["provider_attempts"] == 1
        assert max(case["work"]["page_bytes"]) <= repo.PAGES.max_bytes
        for arm in repo.ARMS:
            assert len(case["paired_ns"][arm]) == 5
            assert case["median_ns"][arm] == median(case["paired_ns"][arm])
        assert case["replay"] == replay(case["prompt"], result["catalog"], case["waves"], case["answer"])
    broad = result["cases"][repo.QUERIES[0]]
    assert broad["work"]["page_rows"] == [32, 32, 3] and broad["hits"] == 67
    assert broad["replay"]["model_turns"] == 4
    assert result["cases"][repo.QUERIES[-1]]["answer"] == []
