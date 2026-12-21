"""MCP adapters for persistent stdio and Streamable HTTP connections."""

import asyncio
import socket
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from typing import Any

import httpx2
import uvicorn
from anyio.abc import ObjectSendStream
from mcp import Client, JSONRPCRequest, StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import MCPServer
from mcp.shared.message import SessionMessage


def _server(functions: list[Callable]) -> MCPServer:
    server = MCPServer("toolplan", log_level="WARNING")
    for fn in functions:
        server.add_tool(fn)
    return server


def serve(functions: list[Callable]) -> None:
    """Expose Python callables using the SDK's generated schemas and validation."""
    _server(functions).run(transport="stdio")


class _LoopbackServer(uvicorn.Server):
    def capture_signals(self):
        # The calling application owns SIGINT and SIGTERM.
        return nullcontext()


@asynccontextmanager
async def loopback(functions: list[Callable]) -> AsyncIterator[str]:
    """Serve SDK tools over real HTTP on an ephemeral local port in this process."""
    app = _server(functions).streamable_http_app(stateless_http=True, json_response=True)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        config = uvicorn.Config(
            app, host=host, port=port, ws="none", log_config=None, access_log=False,
            lifespan="on", timeout_graceful_shutdown=5,
        )
        server = _LoopbackServer(config)
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if task.done():
                    raise RuntimeError("MCP HTTP server stopped during startup")
                await asyncio.sleep(0.001)
            yield f"http://{host}:{port}/mcp"
        finally:
            server.should_exit = True
            await task


class _CountRequests(ObjectSendStream[SessionMessage]):
    """Observe client requests at the transport boundary, excluding notifications."""

    def __init__(self, stream: ObjectSendStream[SessionMessage], counts: Counter[str]):
        self.stream = stream
        self.counts = counts

    async def send(self, message: SessionMessage) -> None:
        await self.stream.send(message)
        payload = message.message
        if isinstance(payload, JSONRPCRequest):
            self.counts[payload.method] += 1

    async def aclose(self) -> None:
        await self.stream.aclose()


@asynccontextmanager
async def _transport(transport, counts: Counter[str]):
    async with transport as (read, write):
        yield read, _CountRequests(write, counts)


async def _catalog(client: Client) -> dict[str, dict]:
    tools = {}
    cursors = set()
    page = await client.list_tools()
    while True:
        for tool in page.tools:
            if tool.name in tools:
                raise ValueError(f"Duplicate MCP tool name {tool.name!r}")
            tools[tool.name] = {
                "name": tool.name,
                "description": tool.description or "",
                "inputSchema": tool.input_schema,
                "outputSchema": tool.output_schema,
            }
        cursor = page.next_cursor
        if cursor is None:
            return tools
        if cursor in cursors:
            raise ValueError("MCP tools/list returned a repeated cursor")
        cursors.add(cursor)
        page = await client.list_tools(cursor=cursor)


class Bridge:
    def __init__(self, client: Client, tools: dict[str, dict], counts: Counter[str]):
        self._client = client
        self.protocol = client.protocol_version
        self.tools = tools
        self.counts = counts

    async def call(self, name: str, arguments: dict) -> Any:
        """Return one representation of the result, never treating errors as data."""
        result = await self._client.call_tool(name, arguments)
        if result.is_error:
            message = " ".join(c.text for c in result.content if c.type == "text")
            raise RuntimeError(f"MCP tool {name!r} failed: {message}")
        if "structured_content" in result.model_fields_set:
            return result.structured_content
        if len(result.content) == 1 and result.content[0].type == "text":
            return result.content[0].text
        return [
            c.model_dump(mode="json", by_alias=True, exclude_none=True)
            for c in result.content
        ]


@asynccontextmanager
async def _connect(transport) -> AsyncIterator[Bridge]:
    counts = Counter()
    async with Client(_transport(transport, counts)) as client:
        yield Bridge(client, await _catalog(client), counts)


@asynccontextmanager
async def connect(
    command: str, args: list[str], env: dict[str, str] | None = None
) -> AsyncIterator[Bridge]:
    """Launch a trusted executable, discover its tools and reuse one SDK client."""
    params = StdioServerParameters(command=command, args=args, env=env)
    async with _connect(stdio_client(params)) as bridge:
        yield bridge


@asynccontextmanager
async def connect_http(url: str) -> AsyncIterator[Bridge]:
    """Connect to a trusted Streamable HTTP endpoint without ambient proxy settings."""
    async with httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(30, read=300)) as http:
        async with _connect(streamable_http_client(url, http_client=http)) as bridge:
            yield bridge
