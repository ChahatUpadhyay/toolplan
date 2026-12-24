"""Replay unversioned v3 examples with the original model-facing plan contract.

Run from the source checkout after the offline tokenizer preflight. The default
checks the current tree against the golden file. With --archive, print the
fixture from a verified v3 git archive instead. No live model calls or timers.
"""

import argparse
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "evidence/phase1/compatibility.json"


def _digest(obj):
    raw = json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _document(task):
    return json.loads(Path(f"examples/{task}.json").read_text(encoding="utf-8"))


def _example(prompt, doc, catalog, result):
    from toolplan.tokens import replay

    # The same plan action and receipt cross the model boundary on every route.
    waves = [[("execute_plan", {"plan": doc}, result)]]
    tokens = replay(prompt, catalog, waves, result["value"])
    return {
        "plan_sha256": _digest(doc), "catalog_sha256": _digest(catalog),
        "tokens": {k: tokens[k] for k in ("total_tokens", "peak_input_tokens", "catalog_tokens")},
        "logical_calls": sum(result["operations"].values()), "receipt": result,
    }


async def _records():
    """Exercise the fifth example against an isolated, deterministic SQLite service."""
    from toolplan.bindings import native_bindings, with_bulk
    from toolplan.bridge import connect_http, loopback
    from toolplan.demo import plan_tool
    from toolplan.optimizer import Optimizer, ReadPolicy
    from toolplan.runtime import Runtime
    from toolplan.source import record_service, supports

    doc = _document("records")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "demo.sqlite"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("CREATE TABLE records(id INTEGER PRIMARY KEY, category, value, note)")
            db.executemany("INSERT INTO records VALUES (?, 1, ?, 'test')",
                           [(i, 299 + i % 2) for i in range(541, 577)])
            db.commit()
        async with record_service(db_path) as provider:
            table = native_bindings([provider.fetch], reads={"fetch"})
            table["fetch"] = with_bulk(table["fetch"], provider.batch, limit=provider.batch_limit)
            policy = ReadPolicy("fixture", provider.push, supports, provider.batch_limit)
            runner = Optimizer(table, policies={"fetch": policy})
            response = await runner.compile(doc).run()
            # Discover the same scoped schema used for the record benchmark.
            async with loopback([provider.fetch, plan_tool(Runtime(table))]) as url, connect_http(url) as mcp:
                catalog = [mcp.tools["fetch"], mcp.tools["execute_plan"]]
            result = {"value": response.value, "operations": response.operations}
            row = _example("Return IDs in input order with value below 300, preserving repeats.",
                           doc, catalog, result)
            row["physical"] = {"v3_record_http": {"provider_requests": provider.requests,
                                                   "ranges": provider.rows}}
            return row


async def _capture():
    # Resolve both examples and runtime from the child working directory.
    import toolplan
    from toolplan.benchmark import PROMPTS
    from toolplan.bindings import Binding
    from toolplan.bridge import connect, connect_http, loopback
    from toolplan.demo import ALLOWED, native, plan_tool, remote
    from toolplan.fixtures import FUNCTIONS
    from toolplan.tokens import ENCODING_NAME
    from toolplan.v3 import run_v3

    if Path(toolplan.__file__).resolve().parent != Path("toolplan").resolve():
        raise RuntimeError("Wrong Toolplan installation")
    prompts = {**PROMPTS, "reuse": "Return low-stock SKUs in request order, preserving repeats."}
    examples, errors = {}, {}
    async with (
        connect(sys.executable, ["-E", "-s", "-B", "-m", "toolplan.server"]) as stdio,
        loopback([*FUNCTIONS, plan_tool(native())]) as url,
        connect_http(url) as http,
    ):
        catalog = [stdio.tools[name] for name in sorted(ALLOWED)] + [stdio.tools["execute_plan"]]
        if http.tools != stdio.tools:
            raise AssertionError("HTTP and stdio catalog mismatch")
        local = plan_tool(native())
        remotes = {"stdio": stdio, "http": http}
        clients = {k: plan_tool(remote(v)) for k, v in remotes.items()}
        for task, prompt in prompts.items():
            doc = _document(task)
            # The demo has only scalar Python bindings. Count calls at that
            # boundary separately from logical work and transport requests.
            with patch.object(Binding, "call", autospec=True, side_effect=Binding.call) as calls:
                result = await local(doc)
                native_calls = calls.await_count
                optimized = await run_v3(doc)
                optimized_calls = calls.await_count - native_calls
            row = examples[task] = _example(prompt, doc, catalog, result)
            if any(optimized[k] != result[k] for k in result):
                raise AssertionError(f"{task}: v3 differs from native")
            physical = row["physical"] = {
                "native": {"python_calls": native_calls},
                "v3": {"python_calls": optimized_calls},
            }
            for transport, client in remotes.items():
                before = client.counts.copy()
                if await clients[transport](doc) != result:
                    raise AssertionError(f"{task}: {transport} differs from native")
                physical[transport] = dict(client.counts - before)
                before = client.counts.copy()
                if await client.call("execute_plan", {"plan": doc}) != result:
                    raise AssertionError(f"{task}: {transport} whole plan differs from native")
                physical[transport + "_plan"] = dict(client.counts - before)

        for case, sku in (("bad_literal", "5"), ("bad_sku", 0)):
            bad = {"steps": [{"id": "item1", "tool": "inventory_get", "args": {"sku": sku}}],
                   "output": {"source": "item1"}}
            errors[case] = {}
            routes = {"native": local, "v3": run_v3, **clients, "stdio_plan": None, "http_plan": None}
            for name, call in routes.items():
                bridge = remotes.get(name.removesuffix("_plan"))
                before = bridge.counts["tools/call"] if bridge else 0
                try:
                    if call is None:
                        await bridge.call("execute_plan", {"plan": bad})
                    else:
                        await call(bad)
                except (ValueError, RuntimeError) as exc:
                    calls = bridge.counts["tools/call"] - before if bridge else 0
                    errors[case][name] = {"type": type(exc).__name__, "message": str(exc),
                                          "mcp_calls": calls}
                else:
                    raise AssertionError(f"{name}: unexpectedly accepted {case}")
    examples["records"] = await _records()
    return {"encoding": ENCODING_NAME, "examples": examples, "errors": errors}


def _worker():
    with patch("tiktoken.load.read_file", side_effect=RuntimeError("Offline tokenizer cache miss")):
        print(json.dumps(asyncio.run(_capture()), sort_keys=True))


def capture(root=ROOT):
    from .token_cache import prepare

    env = dict(os.environ, TIKTOKEN_CACHE_DIR=str(prepare(ROOT / ".scratch/tokenizer")))
    env.pop("PYTHONPATH", None)
    # Run this driver against the selected checkout, including its stdio server.
    runner = "import runpy, sys; runpy.run_path(sys.argv[1])['_worker']()"
    cmd = [sys.executable, "-E", "-s", "-B", "-c", runner, str(Path(__file__).resolve())]
    # MCP logs expected failures to stderr during the negative cases.
    child = subprocess.run(cmd, cwd=root, env=env, timeout=60, capture_output=True)
    if child.returncode:
        raise RuntimeError(child.stderr.decode(errors="replace"))
    return json.loads(child.stdout)


def main():
    from .baseline import REVISION, unpack

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="print reference JSON using a pinned v3 git archive")
    args = parser.parse_args()
    if args.archive:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            unpack(args.archive, src)
            reference = {"revision": REVISION, **capture(src)}
            print(json.dumps(reference, sort_keys=True, indent=2))
    else:
        expected = json.loads(FIXTURE.read_bytes())
        if expected != {"revision": REVISION, **capture()}:
            parser.error("Compatibility mismatch. Run pytest tests/test_compatibility.py -vv for details.")
        print("Verified v3 examples, errors, call counts, schemas and replay tokens against " + REVISION)


if __name__ == "__main__":
    main()
