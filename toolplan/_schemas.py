"""Regenerate packaged schemas from this checkout with python -m toolplan._schemas."""

import json
from pathlib import Path

from .runtime import Plan
from .sdk import ERROR_CODES, VERSION


def _object(properties, optional=()):
    return {"type": "object", "properties": properties, "additionalProperties": False,
            "required": [key for key in properties if key not in optional]}


def _array(item):
    return {"type": "array", "items": item}


def definitions():
    string = {"type": "string"}
    number = {"type": "number", "minimum": 0}
    count = {"type": "integer", "minimum": 0}
    flag = {"type": "boolean"}
    version = {"const": VERSION, "type": "string"}
    plan = Plan.model_json_schema()
    plan["required"].insert(0, "version")
    plan["properties"]["version"] = version
    binding = _object({"name": {"type": "string", "minLength": 1}, "readOnly": flag,
                       "inputSchema": {"type": "object"},
                       "bulkLimit": {"type": "integer", "minimum": 2}}, ("bulkLimit",))
    decision = _object({"tool": string, "route": string, "logical": count, "dispatched": count,
                        "calls": count, "estimates_ms": {"type": "object", "additionalProperties": number},
                        "elapsed_ms": number, "reason": string, "drift": flag,
                        "estimated_attempts": count, "attempts": count, "returned_bytes": count,
                        "estimated_bytes": {"type": ["integer", "null"], "minimum": 0},
                        "rejected": {"type": "object", "additionalProperties": string}},
                       ("reason", "drift", "estimated_attempts", "attempts", "returned_bytes",
                        "estimated_bytes", "rejected"))
    trace = _array(decision)
    counts = {"type": "object", "additionalProperties": count}
    report = _object({"outcomes": _array({"enum": ["completed", "failed", "skipped", "unknown"]}),
                      "writes": _array(count), "attempts": count, "returned_bytes": count})
    result = _object({"version": version, "value": {}, "operations": counts, "trace": trace,
                      "protocol": string, "requests": counts, "runs": _array(trace),
                      "provider_totals": counts, "report": report},
                     ("trace", "protocol", "requests", "runs", "provider_totals", "report"))
    error = _object({"version": version, "error": _object({
        "code": {"enum": list(ERROR_CODES)}, "message": string, "report": report}, ("report",))})
    step = _object({"id": string, "tool": string, "readOnly": flag,
                    "logicalCalls": {"type": ["integer", "null"], "minimum": 0},
                    "references": _array(string), "reuseAllowed": flag,
                    "routes": {"type": "object", "additionalProperties": string}}, ("routes",))
    explanation = _object({"version": version, "legacy": flag, "stages": _array(_array(step)),
                           "maxCalls": count, "concurrency": count, "outputSource": string,
                           "routingMode": string}, ("routingMode",))
    for name, body in (("plan", plan), ("binding", binding), ("result", result),
                       ("trace", trace), ("error", error), ("explanation", explanation)):
        yield name, {"$schema": "https://json-schema.org/draft/2020-12/schema",
                     "$id": f"urn:toolplan:{VERSION}:{name}", **body}


if __name__ == "__main__":
    root = Path(__file__).parent / "schemas"
    root.mkdir(exist_ok=True)
    for name, body in definitions():
        (root / f"{name}.json").write_text(json.dumps(body, indent=2) + "\n",
                                          encoding="utf-8", newline="\n")
