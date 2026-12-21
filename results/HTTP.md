# Stock lookup over HTTP

31 reads, concurrency 8, 30 measured runs and 3 warm-ups per route. The inventory service waits 80 ms per HTTP request. The MCP client adds 5 ms per tool invocation to simulate a relay.

| Route | MCP calls | Provider requests | Peak provider concurrency | Replay tokens | p50 ms | p95 ms |
|---|---:|---:|---:|---:|---:|---:|
| mcp_tools | 31 | 31 | 8 | 1,478 | 526.42 | 624.12 |
| mcp_compiled | 31 | 31 | 8 | 924 | 506.91 | 710.75 |
| mcp_plan | 1 | 31 | 8 | 924 | 402.66 | 481.82 |
| native | 0 | 31 | 8 | 924 | 404.25 | 503.83 |
| mcp_bulk | 1 | 1 | 1 | 932 | 108.37 | 134.15 |
| native_bulk | 0 | 1 | 1 | 924 | 92.23 | 108.65 |

All routes read every SKU once and returned 5, 9, 18, 27 and 31. The first four routes use single-item GETs. The final two use the provider's explicit bulk POST, which accepts the entire mapped read. The compiler only combines reads when the host registers a compatible bulk binding.

Python MCP SDK 2.3.0 uses Streamable HTTP 2026-07-28. The client, MCP server and provider share one process and event loop. Both HTTP links use real loopback TCP sockets. Configured waits are artificial. Counts exclude startup and discovery. Tokens use o200k_base replay with the relevant schemas and one grouped action plus a final response. Latency excludes model inference and token counting.

## Fault injection

An injected 503 on SKU 5 caused one extra read and a correct final result. A separate simulated write committed in memory and lost its acknowledgement. The runtime reported an unknown outcome, did not repeat the write and stopped its dependent step.

[Full samples, request counts and fault results](http.json)
