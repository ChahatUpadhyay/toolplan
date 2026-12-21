# Live inventory test

One trial per route. Both used two fresh Codex CLI calls. Input totals include the CLI's own instructions and any cached input. The first call proposed real tool arguments. After validation the host executed them on the same local inventory service. The second call received the results and returned a final answer. No expected answer was sent to the model.

| Route | Correct | Input | Cached input | Output | MCP calls | API requests | Elapsed s |
|---|---|---:|---:|---:|---:|---:|---:|
| mcp_tools | True | 23,246 | 17,664 | 395 | 31 | 31 | 19.55 |
| native | True | 22,872 | 17,664 | 148 | 0 | 31 | 13.58 |

Elapsed time sums two CLI launches including inference and one measured tool run. The provider waits 80 ms per request. The MCP client adds 5 ms per tool call. Fixed order and caching can affect this single trial. It does not establish a general speedup or a billing estimate. [Inspect prompts, generated arguments, results and usage](live.json).

Usage comes from the CLI's [turn.completed events](https://developers.openai.com/codex/noninteractive/). The default model was used. These events did not identify the exact model revision.
