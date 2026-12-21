import asyncio

from scale.proof import demonstrate


def test_public_example():
    stats = asyncio.run(demonstrate())
    assert stats["mcp"]["mcp"] == stats["mcp"]["sql"] == 12
    assert stats["v3"]["ranges"] == 9
    assert stats["v3"]["sql"] == stats["v2_tuned"]["sql"] == 2
    assert stats["mcp_query"]["mcp"] == 1
