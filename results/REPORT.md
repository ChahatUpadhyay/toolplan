# Toolplan benchmark

200 measured runs and 10 warm-ups per row on Windows AMD64, Python 3.12.16. Official Python MCP SDK 2.3.0 over stdio, protocol 2026-07-28.

Each MCP round trip is an observed request with a successful response. Concurrent requests count separately. Turns and tokens describe a deterministic transcript replay with a final answer. Latency measures execution only.

| Workflow | Route | MCP trips | Turns | Input | Output | Total | Scoped total | p50 ms | p95 ms |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| inventory | mcp_tools | 24 | 2 | 2,177 | 276 | 2,453 | 1,651 | 40.501 | 96.653 |
| inventory | mcp_compiled | 24 | 2 | 1,560 | 124 | 1,684 | 882 | 41.160 | 96.051 |
| inventory | mcp_plan | 1 | 2 | 1,560 | 124 | 1,684 | 882 | 2.508 | 6.186 |
| inventory | native | 0 | 2 | 1,560 | 124 | 1,684 | 882 | 0.528 | 1.368 |
| repository | mcp_tools | 4 | 3 | 2,048 | 78 | 2,126 | 1,130 | 7.102 | 18.080 |
| repository | mcp_compiled | 4 | 2 | 1,540 | 98 | 1,638 | 974 | 7.258 | 19.453 |
| repository | mcp_plan | 1 | 2 | 1,540 | 98 | 1,638 | 974 | 2.134 | 5.253 |
| repository | native | 0 | 2 | 1,540 | 98 | 1,638 | 974 | 0.267 | 0.604 |
| checkout | mcp_tools | 4 | 5 | 3,123 | 107 | 3,230 | 2,115 | 8.004 | 20.535 |
| checkout | mcp_compiled | 4 | 2 | 1,593 | 127 | 1,720 | 1,274 | 8.334 | 20.994 |
| checkout | mcp_plan | 1 | 2 | 1,593 | 127 | 1,720 | 1,274 | 2.164 | 5.531 |
| checkout | native | 0 | 2 | 1,593 | 127 | 1,720 | 1,274 | 0.269 | 0.644 |

## What the routes measure

- `mcp_tools` is a hand-written host using the six primitive tools. It groups independent calls.
- `mcp_compiled` runs the plan on the client and dispatches each primitive over MCP.
- `mcp_plan` sends one plan to an actual MCP tool that runs the same native compiler on the server.
- `native` runs the plan in the host process without a protocol exchange.

## Measurement boundaries

One server launch and catalog discovery took 981.71 ms and 2 requests once per session. Native binding construction took 11.33 ms and client adapter binding took 5.43 ms. These one-off observations are separate from the table.

All paths check the same final value and primitive counts after each run. The inventory run uses three waves of eight reads. Repository search precedes three overlapping reads. The cart performs four dependent operations. All tools run on deterministic in-memory data. No network service, model inference, prompt processing, or human wait is timed. These results characterize local dispatch and the chosen host policy, not production response times.

The baseline model can issue all 24 inventory reads in one action. The host executes them eight at a time. If the model instead chose each group of eight separately, the inventory baseline would use 4,716 tokens. Each compiled workflow uses one plan action and a final answer.

Token counts use tiktoken 0.14.0 with `o200k_base` on the first measured transcript. Each turn includes the whole prior history and the six discovered tool definitions. Compiled routes also include the plan schema, instructions and generated plan. Scoped total instead exposes only the relevant primitive definitions, assuming perfect routing. There is no provider framing, hidden reasoning or caching adjustment. These are exact counts for the serialized examples, not provider usage reports.

Variant order is shuffled in each block with seed 42. p50 is the median and p95 uses nearest rank. Timings include plan cache lookup, argument checks, execution and aggregation. First client compilation is recorded separately. A positive warm-up count primes the server plan cache.

[Raw measurements and checks](measurements.json) · [Tokenized conversation inputs and outputs](transcripts.json)
