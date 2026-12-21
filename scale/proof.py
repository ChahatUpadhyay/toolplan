"""Run the five benchmark paths on a tiny synthetic fixture without a model."""

import asyncio

import duckdb

from .harness import ARMS, Task, session


async def demonstrate():
    # Each of the twenty partitions holds 100 rows. In partition p, the first
    # p rows have a qualifying fare, so the expected counts are easy to inspect.
    parts = (9, 1, 9, 2, 3, 4, 5, 6, 7, 8, 1, 6)
    task = Task(parts, "fare", 2500)
    with duckdb.connect(config={"threads": 2}) as db:
        db.execute("""
            CREATE TABLE trips AS
            SELECT i + 1 AS id, 1 AS pickup, 2 AS dropoff, 1 AS payment,
                   IF(i % 100 < (i // 100) + 1, 2500, 1000) AS fare, 350 AS distance
            FROM range(2000) AS r(i)
        """)
        async with session(db, 2000) as h:
            expected = h.source.oracle(task)
            if expected != list(parts):
                raise AssertionError("fixture counts changed")
            print("Qualifying counts in request order:", expected)
            print(f"{'Method':<14} {'Route':<14} {'MCP calls':>10} {'SQL statements':>16} {'Ranges':>8}")
            observed = {}
            for arm in ARMS:
                stats, _ = await h.trial(arm, task, expected)
                observed[arm] = stats
                print(f"{arm:<14} {stats['route']:<14} {stats['mcp']:>10} "
                      f"{stats['sql']:>16} {stats['ranges']:>8}")
            print("All five methods matched the expected counts, including repeats.")
            return observed


if __name__ == "__main__":
    asyncio.run(demonstrate())
