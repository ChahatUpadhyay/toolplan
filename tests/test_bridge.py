"""Exercise a real, separate MCP process on SDK stdio."""

import asyncio
import os
import sys
from collections import Counter
from unittest.mock import AsyncMock

import pytest
from mcp import ListToolsResult, Tool
from mcp.types import CallToolResult, TextContent

from toolplan.bridge import Bridge, _catalog, connect


SERVER = """
import os
from toolplan.bridge import serve

def lookup(key: int) -> dict[str, int]:
    '''Find a record.'''
    if key < 0:
        raise ValueError("negative key")
    return {"key": key, "pid": os.getpid(), "extra": int(os.environ["EXTRA"])}

serve([lookup])
"""


def test_subprocess_discovery_concurrency_and_errors():
    async def exercise():
        async with connect(sys.executable, ["-c", SERVER], {"EXTRA": "41"}) as bridge:
            assert bridge.protocol == "2026-07-28"
            assert set(bridge.tools) == {"lookup"}
            schema = bridge.tools["lookup"]
            assert schema["description"] == "Find a record."
            assert schema["inputSchema"]["properties"]["key"]["type"] == "integer"
            assert schema["outputSchema"]["type"] == "object"
            assert bridge.counts == Counter({"server/discover": 1, "tools/list": 1})

            results = await asyncio.gather(
                *(bridge.call("lookup", {"key": i}) for i in range(4))
            )
            assert [row["key"] for row in results] == list(range(4))
            assert all(row["extra"] == 41 for row in results)
            assert all(row["pid"] != os.getpid() for row in results)
            with pytest.raises(RuntimeError, match="lookup"):
                await bridge.call("lookup", {"key": -1})
            assert bridge.counts["tools/call"] == 5

    asyncio.run(exercise())


def test_paginated_discovery():
    first = Tool(name="one", input_schema={"type": "object"})
    second = Tool(name="two", input_schema={"type": "object"})
    client = AsyncMock()
    client.list_tools.side_effect = [
        ListToolsResult(tools=[first], next_cursor="more"),
        ListToolsResult(tools=[second]),
    ]
    assert set(asyncio.run(_catalog(client))) == {"one", "two"}
    client.list_tools.assert_awaited_with(cursor="more")


def test_text_only_and_structured_results():
    text = TextContent(type="text", text="unstructured")
    client = AsyncMock()
    client.call_tool.side_effect = [
        CallToolResult(content=[text]),
        CallToolResult(content=[text], structured_content=False),
        CallToolResult(content=[text], structured_content=None),
    ]
    bridge = Bridge(client, {}, Counter())
    assert asyncio.run(bridge.call("demo", {})) == "unstructured"
    assert asyncio.run(bridge.call("demo", {})) is False
    assert asyncio.run(bridge.call("demo", {})) is None
