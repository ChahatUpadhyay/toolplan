"""SQL projection and filtering over a real HTTP connection to a temporary DB."""

import asyncio
import sqlite3
from contextlib import closing
from threading import get_ident
from unittest.mock import AsyncMock, Mock, call

import pytest

from toolplan.runtime import Output
from toolplan.source import record_service, supports


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "read-only #records.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE records(id INTEGER PRIMARY KEY, category INTEGER NOT NULL, "
            "value INTEGER NOT NULL, note TEXT NOT NULL)"
        )
        db.executemany("INSERT INTO records VALUES (?, ?, ?, ?)", [
            (1, 2, 7, "not returned " * 100),
            (2, 4, -3, "two"),
            (3, 4, 0, "three"),
            (5, 6, 2**63 - 1, "max"),
        ])
        db.commit()
    return path


def _output(select="id", field="value", op="lt", value=1):
    return Output(source="records", select=select,
                  where={"field": field, "op": op, "value": value})


def test_reads_and_filtered_projection(database, monkeypatch):
    async def run():
        async with record_service(database, delay_ms=10, batch_limit=4) as service:
            ids = [3, 1, 3, 2]
            args = [{"id": key} for key in ids]
            delay = AsyncMock(wraps=asyncio.sleep)
            monkeypatch.setattr("toolplan.source.asyncio", Mock(wraps=asyncio, sleep=delay))
            rows = await asyncio.gather(*(service.fetch(key) for key in ids))
            assert delay.await_args_list == [call(0.010)] * 4
            assert [r["id"] for r in rows] == ids
            assert rows[0] == {"id": 3, "category": 4, "value": 0, "note": "three"}
            assert service.requests == service.rows == 4
            service.reset()
            assert service.requests == service.rows == service.response_bytes == 0
            assert await service.batch(args) == rows
            assert (service.requests, service.rows) == (1, 4)
            assert service.response_bytes > 1200

            service.reset()
            queries, threads = [], set()

            def observe(sql):
                threads.add(get_ident())
                queries.append(sql)

            service._db.set_trace_callback(observe)
            assert await service.push(args, _output("value")) == [
                (True, 0), (False, None), (True, 0), (True, -3)
            ]
            assert service.response_bytes == len(b"[[0,0],[2,0],[3,-3]]")
            assert (service.requests, service.rows) == (1, 4)
            assert "SELECT w.key, r.value " in queries[-1]
            assert "WHERE r.value < 1" in queries[-1]
            assert all("r.note" not in sql for sql in queries)

            pick = Output(source="records", select="category")
            assert await service.push(args, pick) == [(True, r["category"]) for r in rows]
            text = _output("note", "category", "eq", 4)
            assert await service.push(args, text) == [
                (True, "three"), (False, None), (True, "three"), (True, "two"),
            ]
            service.reset()
            assert await service.push(args, _output(value=-(2**63))) == [(False, None)] * 4
            assert service.response_bytes == len(b"[]")
            assert await service.push([{"id": 5}], _output(op="eq", value=2**63 - 1)) == [
                (True, 5)
            ]
            assert len(threads) == 1 and get_ident() not in threads

    asyncio.run(run())


def test_bad_http_rows_abort_before_reassembly(database, monkeypatch):
    async def run():
        async with record_service(database) as service:
            args = [{"id": 1}, {"id": 2}]
            first, second = await service.batch(args)
            post = AsyncMock()
            monkeypatch.setattr(service, "_post", post)
            for rows in (
                None, {}, [first], [first, first], [second, first], [None, second],
                [dict(first, id=True), second], [dict(first, value="7"), second],
                [dict(first, category=False), second], [dict(first, note=2), second],
                [dict(first, extra="unexpected"), second],
            ):
                post.return_value = rows
                with pytest.raises(ValueError):
                    await service.batch(args)
            post.return_value = [second]
            with pytest.raises(ValueError):
                await service.fetch(1)
            for pairs in (
                None, [[0, 1]], [[0, 1], [0, 1]], [[1, 2], [0, 1]],
                [[False, 1], [1, 2]], [[-1, 2], [0, 1]], [[0, 1], [2, 2]],
                [[0, 2], [1, 1]], [[0, True], [1, 2]], [[0], [1, 2]],
            ):
                post.return_value = pairs
                with pytest.raises(ValueError):
                    await service.push(args, Output(source="records", select="id"))
            post.return_value = [[0, 5]]
            with pytest.raises(ValueError):
                await service.push(args, _output("value"))
            post.return_value = []
            with pytest.raises(ValueError):
                await service.push(args, _output(field="id", op="eq", value=1))

    asyncio.run(run())


def test_missing_ids_do_not_disappear_behind_filters(database):
    async def run():
        async with record_service(database) as service:
            args = [{"id": 1}, {"id": 4}, {"id": 1}]
            with pytest.raises(ValueError, match="missing"):
                await service.fetch(4)
            with pytest.raises(ValueError, match="missing"):
                await service.batch(args)
            with pytest.raises(ValueError, match="missing"):
                await service.push(args, _output(value=-500))
            with pytest.raises(ValueError, match="missing"):
                await service.push(args, Output(source="records", select="id"))
            assert (service.requests, service.rows) == (4, 10)

    asyncio.run(run())


def test_payload_validation_on_both_sides_and_read_only(database):
    async def run():
        async with record_service(database, batch_limit=2) as service:
            for key in [True, 0, -1, "3", 1.0, None, 2**63]:
                with pytest.raises(ValueError):
                    await service.fetch(key)
            for bad in [[], [{"id": 1}] * 3, [{}], [1], [{"id": 1, "extra": 2}]]:
                with pytest.raises(ValueError):
                    await service.batch(bad)
            invalid = [
                _output(select=None), _output(select="id, note"),
                _output(field="category OR 1=1"), _output(field="note"),
                _output(op="contains"), _output(value=False), _output(value=3.2),
                _output(value="1"), _output(value=2**63), _output(value=-2**63 - 1),
            ]
            for output in invalid:
                assert not supports(output)
                with pytest.raises(ValueError):
                    await service.push([{"id": 1}], output)
            assert service.requests == 0

            for payload in [
                {"ids": [1, 2, 3]}, {"ids": [False]}, {"ids": [2**63]},
                {"ids": [1], "sql": "DELETE FROM records"}, None,
                *({"ids": [1], "output": output.model_dump()} for output in invalid),
            ]:
                response = await service._client.post("/records", json=payload)
                assert response.status_code == 400
            for content in [b"garbage", b" " * 150_000 + b'{"ids":[1]}']:
                response = await service._client.post("/records", content=content)
                assert response.status_code == 400
            assert service.rows == 0
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                service._db.execute("DELETE FROM records")
            assert (await service.fetch(3))["value"] == 0

    asyncio.run(run())


def test_invalid_configuration_and_cleanup(database):
    async def run():
        for options in [
            {"delay_ms": -1}, {"delay_ms": float("nan")}, {"delay_ms": float("inf")},
            {"batch_limit": True}, {"batch_limit": 0}, {"batch_limit": 4097},
        ]:
            with pytest.raises(ValueError):
                async with record_service(database, **options):
                    pytest.fail("invalid configuration")
        with pytest.raises(RuntimeError, match="interrupted"):
            async with record_service(database) as service:
                raise RuntimeError("interrupted")
        with pytest.raises(RuntimeError, match="closed"):
            await service.fetch(1)
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            service._db.execute("SELECT 1")

    asyncio.run(run())
