"""Host-only, text-only Responses transport for the constrained Phase 6 pilot.

Use with scale.phase6_live.run_live and an explicit Approval. Importing this file
does not read credentials. Every generation requires its own remote token count.
No SDK retries, agent tools, file access, alternate endpoints or CLI fallback.
"""

import json
from importlib.metadata import version
from pathlib import Path
import re

import httpx2

from scale.inference import EFFORT, MODEL, _decode
from scale.phase6_live import MAX_INPUT, MAX_OUTPUT, RESERVE, MAX_TURNS, Reply, Stop, authorize, run_live
from scale.provenance import fingerprint, sha


_ENDPOINT = "https://api.openai.com/v1/responses"


def _json(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def _counts(rows):
    """Project only counts, even when the local interface returned more fields."""
    if type(rows) is list and rows and all(type(r) is dict for r in rows):
        if len(rows) == 1 and type(rows[0].get("value")) is list:
            values = rows[0]["value"]
            clean = [{"value": values}]
        else:
            values = [r.get("hits") for r in rows]
            clean = [{"hits": n} for n in values]
        if 1 <= len(values) <= 20 and all(type(n) is int and 0 <= n <= 5_000_000 for n in values):
            return clean
    raise Stop("invalid_counts")


def _input(messages, tools, previous):
    """Use the same catalog and strict JSON instructions as the offline interface."""
    roles = [m["role"] for m in messages]
    if previous:
        if roles != ["tool"] or tools is not None:
            raise Stop("invalid_delta")
        items = []
    else:
        if roles not in (["system", "user"], ["system", "user", "assistant", "tool"]) or not tools:
            raise Stop("invalid_history")
        items = [
            {"role": "system", "content": messages[0]["content"] + "\nAllowed schemas " + _json(tools)},
            {"role": "user", "content": messages[1]["content"]},
        ]
        if len(roles) == 4:
            items.append({"role": "assistant", "content": _json(messages[2]["content"])})
    if roles[-1] == "tool":
        # Plain JSON planning uses no provider-side function calls. Never promote
        # the host's already-validated numeric aggregates to an instruction role.
        items.append({"role": "user", "content": _json({"tool_data": _counts(messages[-1]["content"])})})
    return items


def _obj(value):
    return value if type(value) is dict else {}


def _reply(response, counted):
    usage = _obj(response.get("usage"))
    details = _obj(usage.get("input_tokens_details"))
    written = details.get("cache_write_tokens")
    split = _obj(details.get("cache_write_tokens_details"))
    short = split.get("ttl_30m_tokens", 0)
    long = split.get("ttl_12h_tokens", 0)
    if (any(type(x) is not int or x < 0 for x in (short, long, written))
            or short + long != written):
        raise Stop("unverified_cache_usage")
    if response.get("service_tier") != "default":
        raise Stop("unsupported_billing_tier")
    if type(usage.get("input_tokens")) is not int or usage["input_tokens"] != counted:
        raise Stop("input_count_mismatch")
    if ("total_tokens" in usage and type(usage.get("output_tokens")) is int and
            usage["total_tokens"] != counted + usage["output_tokens"]):
        raise Stop("usage_mismatch")
    value = None
    if response.get("status") == "completed" and not response.get("error"):
        try:
            parts = [v for v in response["output"] if v["type"] != "reasoning"]
            message, = parts
            part, = message["content"]
            if (message["type"] == "message" and message["role"] == "assistant"
                    and part["type"] == "output_text" and type(part["text"]) is str):
                value = _decode(part["text"])
        except (TypeError, KeyError, ValueError, RecursionError):
            pass  # Still settle this turn and record a failed attempt.
    return Reply(value, response.get("model"), _obj(response.get("reasoning")).get("effort"),
                 counted, usage.get("output_tokens"), details.get("cached_tokens"),
                 short, long, failed=type(value) is not dict)


class Responses:
    """Instantiate only after confirming the account uses approved standard rates."""

    model = MODEL
    effort = EFFORT
    version = "responses-httpx2-" + version("httpx2") + "-" + sha(Path(__file__).read_bytes())[:16]

    def __init__(self, credential, *, standard_pricing_confirmed=False, audit=None):
        if not callable(credential) or standard_pricing_confirmed is not True:
            raise PermissionError("Standard metering and a host credential callback required")
        self._credential = credential
        self._audit = audit
        self.verified_limits = True

    async def open(self, *, persistent):
        key = self._credential()
        if type(key) is not str or not re.fullmatch(r"[A-Za-z0-9._~-]{1,4096}", key):
            raise PermissionError("No usable API credential")
        client = httpx2.AsyncClient(trust_env=False, follow_redirects=False, timeout=90,
                                    headers={"Authorization": "Bearer " + key,
                                             "Accept-Encoding": "identity"})
        return _Connection(client, persistent, self._audit)


async def run_pilot(database, output, *, approval, credential, standard_pricing_confirmed=False,
                    archive=None):
    """Require host authorization. Keep a redacted HTTP journal even if settlement halts."""
    adapter = Responses(credential, standard_pricing_confirmed=standard_pricing_confirmed)
    authorize(approval, adapter)
    if output.exists():
        raise FileExistsError("Choose a new capture path")
    with output.with_suffix(".http.jsonl").open("x", encoding="utf8", newline="\n") as log:
        def audit(record):
            log.write(_json(record) + "\n")
            log.flush()
        adapter._audit = audit
        audit({"schedule": approval.schedule_id, "adapter": adapter.version,
               "max_charge_usd": str(min(approval.ceiling_usd, MAX_TURNS * RESERVE))})
        return await run_live(database, output, approval=approval, adapter=adapter, archive=archive)


def _meter(data):
    """Retain numeric evidence before validation without saving provider errors, IDs or text."""
    usage = _obj(data.get("usage"))
    details = _obj(usage.get("input_tokens_details"))
    writes = _obj(details.get("cache_write_tokens_details"))
    counts = {key: source.get(key) for source, keys in (
        (usage, ("input_tokens", "output_tokens", "total_tokens")),
        (details, ("cached_tokens", "cache_write_tokens")),
        (writes, ("ttl_30m_tokens", "ttl_12h_tokens"))) for key in keys}
    return {**{k: n if type(n) is int and n >= 0 else None for k, n in counts.items()},
            "model_ok": data.get("model") == MODEL, "standard": data.get("service_tier") == "default",
            "effort_ok": _obj(data.get("reasoning")).get("effort") == EFFORT}


class _Connection:
    def __init__(self, client, persistent, audit):
        self.client = client
        self.persistent = persistent
        self.previous = None
        self.used = 0
        self.audit = audit

    async def close(self):
        self.previous = None
        self.used = 2
        await self.client.aclose()

    async def _post(self, suffix, body):
        if self.audit:
            self.audit({"attempt": "count" if suffix else "generation",
                        "input_digest": fingerprint(body["input"]), "delta": "previous_response_id" in body})
        try:
            raw = bytearray()
            async with self.client.stream("POST", _ENDPOINT + suffix, json=body) as response:
                if response.status_code != 200:
                    raise Stop("provider_http_error")
                async for block in response.aiter_raw():
                    if len(raw) + len(block) > 1_048_576:
                        raise Stop("oversize_response")
                    raw.extend(block)
            value = _decode(raw)
            if type(value) is dict:
                return value
        except (httpx2.HTTPError, ValueError, TypeError, RecursionError):
            pass
        raise Stop("unverifiable_provider_response")

    async def send(self, messages, *, tools, max_input_tokens, max_output_tokens):
        if (max_input_tokens != MAX_INPUT or max_output_tokens != MAX_OUTPUT
                or self.used >= (2 if self.persistent else 1)
                or (self.used == 1 and not self.previous)):
            raise Stop("invalid_turn")
        self.used += 1
        body = {"model": MODEL, "reasoning": {"effort": EFFORT},
                "input": _input(messages, tools, self.previous)}
        if self.previous:
            body["previous_response_id"] = self.previous
        count = await self._post("/input_tokens", body)
        n = count.get("input_tokens")
        if self.audit:
            self.audit({"count": n if type(n) is int else None})
        if (count.get("object") != "response.input_tokens"
                or type(n) is not int or not 0 < n <= MAX_INPUT):
            raise Stop("invalid_or_oversize_context")
        retain = self.persistent and self.used == 1
        data = await self._post("", {**body, "max_output_tokens": MAX_OUTPUT, "store": retain,
                                     "truncation": "disabled", "service_tier": "default"})
        if self.audit:
            self.audit({"reported": _meter(data)})
        reply = _reply(data, n)
        if self.audit:
            self.audit({"answer_digest": None if reply.failed else fingerprint(reply.content)})
        if retain and not reply.failed:
            previous = data.get("id")
            if type(previous) is not str or not re.fullmatch(r"resp_[a-zA-Z0-9_-]{1,256}", previous):
                raise Stop("missing_response_id")
            self.previous = previous
        return reply
