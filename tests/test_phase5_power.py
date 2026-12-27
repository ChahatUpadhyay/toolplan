"""Small synthetic power records. No real archive, external endpoint or model."""

import asyncio
from contextlib import closing
import hashlib
import sqlite3
from zipfile import ZipFile

import pytest

from scale import phase5_power as power
from toolplan import ToolplanError
from toolplan.tokens import replay


def make_archive(tmp_path):
    path = tmp_path / "test.zip"
    with ZipFile(path, "w") as z:
        z.writestr(power.MEMBER, "Date;Time;Global_active_power;Additional\r\n"
                   "1/1/2001;00:00:00;0.299;1\r\n"
                   "1/1/2001;00:01:00;0.300;1\r\n"
                   "1/1/2001;00:02:00;?;1\r\n"
                   "1/1/2001;01:00:00;;1\r\n"
                   "1/1/2001;23:00:00;1.000;1\r\n"
                   "1/1/2001;23:01:00;0.000;1\r\n\r\n")
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def sample(tmp_path):
    archive, digest = make_archive(tmp_path)
    path = tmp_path / "readings.sqlite"
    hist, metadata = power._prepare(archive, path, digest, 6)
    return path, hist, metadata


def test_exact_decimal_import_retains_nulls_and_empty_buckets(sample):
    path, hist, metadata = sample
    assert metadata["nulls"] == 2 and metadata["rows"] == 6
    assert metadata["nulls_by_hour"][:3] == [1, 1, 0]
    assert metadata["database_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    cases = power.tasks(hist)
    assert cases["ordered-0"]["answer"][:3] == [2, 0, None]
    assert cases["absent"]["answer"] == [1, None, 1]
    assert cases["empty"]["answer"] == []
    assert cases["ordered-1000000"]["answer"][:3] == [0, 0, None]
    assert cases["repeated-1000"]["answer"][23:25] == [1, 1]


def test_reject_invalid_archive_or_inexact_conversion(tmp_path):
    path, digest = make_archive(tmp_path)
    with pytest.raises(ValueError, match="hash mismatch"):
        power._prepare(path, tmp_path / "unused.sqlite", "f" * 64, 6)
    assert not (tmp_path / "unused.sqlite").exists()
    with pytest.raises(ValueError, match="minute count"):
        power._prepare(path, tmp_path / "other.sqlite", digest, 7)
    for value in (b"-1", b"1.2341", b"1.2e1"):
        with pytest.raises(ValueError):
            power._watts(value)
    assert power._watts(b"3.0000") == 3000
    assert power._watts(b"0.3") == 300


def test_paired_compact_projection_and_dedicated_query(sample):
    path, hist, metadata = sample
    data = asyncio.run(power.measure(path, hist, metadata["database_sha256"]))
    assert len(data["samples"]) == 36 and data["schedule"] == power.schedule()
    for pair, row in zip(data["schedule"], data["samples"], strict=True):
        assert row["task"] == pair["task"] and row["trial"] == pair["trial"]
        assert sorted(pair["arms"]) == sorted(power.ARMS)
        task = data["tasks"][row["task"]]
        assert row["compact"]["route"] == ("push" if task["hours"] else None)
        assert row["dedicated"]["route"] == "dedicated"
        for arm in power.ARMS:
            obs = row[arm]
            assert obs["ns"] > 0 and obs["sql"] == int(bool(task["hours"]))
            assert obs["buckets"] == len(set(task["hours"]))
            assert obs["waves"][0][0][2]["value"] == task["answer"]
            assert obs["tokens"] == replay(task["prompt"], data["tools"][arm], obs["waves"], task["answer"])
    assert power._digest(path) == metadata["database_sha256"]


@pytest.mark.parametrize("arm", power.ARMS)
def test_host_rejects_ungranted_threshold_before_sql(sample, arm):
    path, hist, metadata = sample

    async def check(reader):
        async with power.session(reader, arm, metadata["database_sha256"]) as task:
            name, args = power.action(task, arm, {"hours": [0], "minimum": 301})
            with pytest.raises(ToolplanError) as exc:
                if name == "plan":
                    await task.run(args)
                else:
                    await task.call(name, **args)
            assert exc.value.code == "access_denied" and reader.sql == 0

    with closing(sqlite3.connect(path)) as db:
        asyncio.run(check(power.Reader(db)))
