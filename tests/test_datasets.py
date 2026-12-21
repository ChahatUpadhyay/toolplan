"""Small synthetic archives exercise the import path offline."""

import hashlib
import io
import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from toolplan import datasets


def _sources(tmp_path, monkeypatch):
    with ZipFile(tmp_path / "movielens.zip", "w") as z:
        z.writestr("ml-1m/movies.dat", "7::Café (2001)::Comedy\n".encode("latin-1"))
        z.writestr("ml-1m/ratings.dat", "".join(
            f"discard-me::7::{stars}::private-time\n" for stars in (1, 3, 5)
        ))
    with ZipFile(tmp_path / "power.zip", "w") as z:
        z.writestr("household_power_consumption.txt",
                   "Date;Time;Global_active_power;Global_reactive_power;Voltage;Other\n"
                   "day;08:00:00;0.299;0;230;0\n"
                   "day;09:00:00;?;?;?;0\n"
                   "day;10:00:00;;0;230;0\n"
                   "day;11:00:00;0.300;0;231;0\n"
                   "day;12:00:00;1.001;0;232;0\n")
    for name, count in (("movielens", 3), ("power", 5)):
        checksum = hashlib.sha256((tmp_path / f"{name}.zip").read_bytes()).hexdigest()
        monkeypatch.setitem(datasets.SOURCES[name], "sha256", checksum)
        monkeypatch.setitem(datasets.SOURCES[name], "source_rows", count)


def test_builds_dense_tables_with_provenance_and_no_user_fields(tmp_path, monkeypatch):
    _sources(tmp_path, monkeypatch)
    monkeypatch.setattr(datasets, "urlopen", Mock(side_effect=AssertionError("network used")))
    built = datasets.prepare(tmp_path)
    assert json.loads((tmp_path / "datasets.json").read_text()) == built
    assert built["power"]["omitted_rows"] == 2
    assert built["movielens"]["omitted_rows"] == 0
    for name, meta in built.items():
        assert meta["rows"] == 3 and meta["matching_rows"] == 1
        assert meta["citation"] and meta["license"]
        path = tmp_path / meta["file"]
        assert meta["db_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        with closing(sqlite3.connect(path)) as db:
            assert not db.execute("PRAGMA index_list(records)").fetchall()
            rows = db.execute("SELECT * FROM records ORDER BY id").fetchall()
        if name == "movielens":
            assert rows == [(i, 7, value, "Café (2001) | Comedy")
                            for i, value in enumerate((1, 3, 5), start=1)]
        else:
            assert rows == [(1, 8, 299, "230 V"), (2, 11, 300, "231 V"), (3, 12, 1001, "232 V")]
        (tmp_path / f"{name}.zip").unlink()
    assert datasets.prepare(tmp_path) == built


def test_rebuild_corrupt_database_from_cached_archive(tmp_path, monkeypatch):
    _sources(tmp_path, monkeypatch)
    first = datasets.prepare(tmp_path)
    db = tmp_path / "power.sqlite"
    db.write_bytes(b"invalid database")
    assert datasets.prepare(tmp_path) == first
    assert datasets._sha256(db) == first["power"]["db_sha256"]


def test_bad_download_is_not_published(tmp_path, monkeypatch):
    archive = io.BytesIO(b"unexpected content")
    archive.geturl = lambda: "https://example.org/test.zip"
    monkeypatch.setattr(datasets, "urlopen", Mock(return_value=archive))
    with pytest.raises(ValueError, match="SHA-256"):
        datasets.prepare(tmp_path)
    assert not list(tmp_path.iterdir())
