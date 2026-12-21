"""Opt-in inference experiment using only the synthetic HTTP inventory task."""

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from time import perf_counter_ns

from .network import CALLS, LOW, PROMPT, SKUS, session
from .runtime import Plan


def _extract(events):
    """Keep generated JSON and usage only. Never store CLI logs or thread IDs."""
    messages, completions = [], []
    for event in events:
        if event["type"] == "item.completed":
            item = event["item"]
            if item["type"] == "agent_message":
                messages.append(item["text"])
            elif item["type"] != "reasoning":
                raise ValueError("unexpected CLI tool activity")
        if event["type"] == "turn.completed":
            completions.append(event["usage"])
    if len(completions) != 1 or not messages:
        raise ValueError("expected a completed generation with reported usage")
    text = messages[-1].strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].removesuffix("```").strip()
    usage = completions[0]
    if not all(type(usage.get(key)) is int for key in ("input_tokens", "output_tokens")):
        raise ValueError("missing input/output counts")
    return json.loads(text), usage


def generate(request):
    """Stateless CLI generation with a fresh empty working directory per turn."""
    cli = shutil.which("codex")
    if not cli:
        raise RuntimeError("live requires the signed-in Codex CLI")
    payload = json.dumps(request, separators=(",", ":"))
    with tempfile.TemporaryDirectory(prefix="toolplan-") as temp:
        argv = [cli, "exec", "--json", "--ephemeral", "--sandbox", "read-only",
                "--skip-git-repo-check", "--no-subagents", "--ignore-user-config", "-"]
        before = perf_counter_ns()
        try:
            proc = subprocess.run(argv, input=payload, text=True, encoding="utf-8",
                                  cwd=temp, capture_output=True, timeout=120)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("planner timed out") from exc
        elapsed = perf_counter_ns() - before
        if proc.returncode:
            raise RuntimeError(f"Codex CLI failed with status {proc.returncode}. Check login and connectivity.")
    result, usage = _extract(json.loads(line) for line in proc.stdout.splitlines() if line.strip())
    return {"request": request, "response": result, "usage": usage, "elapsed_ms": elapsed / 1e6}


def validate_action(action, route):
    """Allow exactly one read per expected SKU. Allow no model-chosen side effects."""
    if not isinstance(action, dict) or set(action) != {"calls"}:
        raise ValueError("expected one calls array")
    calls = action["calls"]
    if route == "mcp_tools":
        if json.dumps(calls, sort_keys=True) != json.dumps(CALLS, sort_keys=True):
            raise ValueError("the planner did not supply 31 ordered single reads")
        return {"calls": calls}
    if route != "native":
        raise ValueError("unexpected live route")
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        raise ValueError("expected one plan call")
    call = calls[0]
    if (set(call) != {"name", "arguments"} or call["name"] != "execute_plan"
            or not isinstance(call["arguments"], dict) or set(call["arguments"]) != {"plan"}):
        raise ValueError("unexpected planner operation")
    raw = call["arguments"]["plan"]
    plan = Plan.model_validate(raw)
    step = plan.steps[0]
    if (len(plan.steps) != 1 or plan.concurrency != 8 or step.tool != "inventory_get"
            or step.args != {"sku": "$item"} or json.dumps(step.each) != json.dumps(SKUS)):
        raise ValueError("expected one map of 31 read-only SKUs with concurrency 8")
    if (plan.output.select != "sku" or plan.output.where is None
            or plan.output.where.model_dump() != {"field": "units", "op": "lt", "value": 5}):
        raise ValueError("expected a projection of SKUs with fewer than five units")
    return {"plan": raw}


async def live(infer=generate):
    """Run four generations. Both approaches choose an action and produce a final answer."""
    base = "Return only JSON. No Markdown or commentary. Do not run commands, use tools or inspect files. "
    records = {}
    async with session() as (bridge, run):
        for route in ("mcp_tools", "native"):
            tools = [bridge.tools["inventory_get"]]
            if route == "native":
                tools.append(bridge.tools["execute_plan"])
                strategy = ("Return one execute_plan call with arguments containing the plan under 'plan'. "
                            "Use a single mapped inventory_get read, concurrency 8 and a projected "
                            "list of qualifying SKU integers. Write the literal ordered array of SKU "
                            "numbers in each. The plan output uses source, where and select.")
            else:
                strategy = ("Return one inventory_get call for each SKU, in order. Group all 31 calls "
                            "in a single calls array. The executor limits concurrency to 8.")
            request = {"instruction": base + "Choose operations for a separate inventory executor. "
                       'Respond as {"calls":[{"name":"...","arguments":{...}}]}. ' + strategy,
                       "user": PROMPT, "tools": tools}
            first = await asyncio.to_thread(infer, request)
            args = validate_action(first["response"], route)
            stats, actions = await run(route, **args)
            followup = {"instruction": base + "Use only the supplied tool results. Return the final "
                        "answer as a JSON array of integers.", "user": PROMPT, "tools": tools,
                        "action": first["response"], "results": [r for _, _, r in actions]}
            second = await asyncio.to_thread(infer, followup)
            correct = json.dumps(second["response"]) == json.dumps(LOW)
            turns = [first, second]
            usage = {k: sum(t["usage"].get(k, 0) for t in turns)
                     for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")}
            records[route] = {"correct": correct, "turns": turns, "usage": usage, "tools": stats,
                              "elapsed_ms": sum(t["elapsed_ms"] for t in turns) + stats["ns"] / 1e6}
    return records


def save_live(directory: Path, records):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "live.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    lines = ["# Live inventory test", "", "One trial per route. Both used two fresh Codex CLI calls. "
             "Input totals include the CLI's own instructions and any cached input. "
             "The first call proposed real tool arguments. After validation the host executed them "
             "on the same local inventory service. The second call received the results and returned "
             "a final answer. No expected answer was sent to the model.", "",
             "| Route | Correct | Input | Cached input | Output | MCP calls | API requests | Elapsed s |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    for name, r in records.items():
        u = r["usage"]
        lines.append(f"| {name} | {r['correct']} | {u['input_tokens']:,} | {u['cached_input_tokens']:,} | "
                     f"{u['output_tokens']:,} | {r['tools']['mcp']} | {r['tools']['api']} | {r['elapsed_ms']/1000:.2f} |")
    lines += ["", "Elapsed time sums two CLI launches including inference and one measured tool run. "
              "The provider waits 80 ms per request. The MCP client adds 5 ms per tool call. "
              "Fixed order and caching can affect this single trial. It does not establish a general speedup "
              "or a billing estimate. [Inspect prompts, generated arguments, results and usage](live.json).",
              "", "Usage comes from the CLI's [turn.completed events](https://developers.openai.com/codex/noninteractive/). "
              "The default model was used. These events did not identify the exact model revision.", ""]
    report = "\n".join(lines)
    (directory / "LIVE.md").write_text(report, encoding="utf-8")
    return report
