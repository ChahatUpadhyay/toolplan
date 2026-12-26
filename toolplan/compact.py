"""A small model-facing vocabulary. Expand into ordinary v1 plans before compiling."""

from copy import deepcopy
from hashlib import sha256
import json
import re

from .sdk import ToolplanError


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def _require(condition):
    if not condition:
        raise ToolplanError("invalid_plan", "Invalid compact plan")


def _index(index, length):
    _require(type(index) is int and 0 <= index < length)
    return index


def _expand_ref(value, count):
    if not isinstance(value, str) or not value.startswith("$") or value.startswith("$$"):
        return value
    root, dot, path = value[1:].partition(".")
    if not root:
        name = "item"
    else:
        _require(re.fullmatch(r"0|[1-9][0-9]?", root))
        name = f"s{_index(int(root), count)}"
    return "$" + name + dot + path


def _short_ref(value, positions):
    if not isinstance(value, str) or not value.startswith("$") or value.startswith("$$"):
        return value
    root, dot, path = value[1:].partition(".")
    return "$" + ("" if root == "item" else str(positions[root])) + dot + path


def _signature(entry):
    """Only abbreviate closed primitive signatures. Preserve constraints elsewhere."""
    schema = entry["inputSchema"]
    props = schema.get("properties", {})
    name = entry["name"]
    label = name if entry["readOnly"] else "!" + name
    if (schema.get("type") == "object" and schema.get("additionalProperties") is False
            and not schema.keys() - {"title", "type", "properties", "required", "additionalProperties"}
            and all(isinstance(field, dict) and not field.keys() - {"title", "type"}
                    and field.get("type") in ("string", "integer", "boolean", "number")
                    and key.isidentifier() for key, field in props.items())):
        args = [key + ("" if key in schema.get("required", ()) else "?") + ":" + field["type"]
                for key, field in props.items()]
        return label + "(" + ",".join(args) + ")"
    return [label, schema]


def _direct(entry):
    # Keep named calls schema-compatible and strip generated titles only.
    item = deepcopy(entry)
    item.pop("bulkLimit", None)
    schema = item["inputSchema"]
    schema.pop("title", None)
    for field in schema.get("properties", {}).values():
        if isinstance(field, dict):
            field.pop("title", None)
    return item


_PAGE = {"name": "page", "description": "Read next result segment once.",
         "inputSchema": {"type": "object", "properties": {"handle": {"type": "string"}},
                         "required": ["handle"], "additionalProperties": False}}


class Vocabulary:
    """Immutable task-local name mapping with a short version tag, never a credential."""

    def __init__(self, catalog, revision):
        self.names = tuple(item["name"] for item in catalog)
        self.ids = {name: index for index, name in enumerate(self.names)}
        self.tag = sha256(_json(["1", catalog, revision]).encode()).hexdigest()[:12]
        self._direct = [_direct(entry) for entry in catalog]
        listing = _json([_signature(item) for item in catalog])
        self._plan = {
            "name": "plan",
            "description": (f"v={self.tag}. s=[[tool,args?,each?],...]. Zero-based tools "
                            f"(! write): {listing}. $=item, $0.field=step 0, $$ escapes. "
                            "o=[step,select?,[field,lt|eq|contains,value]?] defaults last. "
                            "c=concurrency."),
            "inputSchema": {"type": "object", "required": ["v", "s"],
                            "properties": {"v": {"type": "string"}, "s": {"type": "array"},
                                           "o": {"type": "array"}, "c": {"type": "integer"}},
                            "additionalProperties": False}}

    def tools(self, mode, paging):
        if mode not in ("direct", "plan"):
            raise ValueError("expected direct or plan mode")
        catalog = self._direct if mode == "direct" else [self._plan]
        if paging and mode == "direct" and "page" in self.ids:
            raise ValueError("page is reserved in direct paging mode")
        return deepcopy([*catalog, _PAGE] if paging else catalog)

    def compact(self, document):
        # The host has already compiled the document, including reference validation.
        positions = {step["id"]: i for i, step in enumerate(document["steps"])}
        rows = []
        for step in document["steps"]:
            if step["tool"] not in self.ids:
                raise ToolplanError("access_denied", "Tool outside task scope")
            row = [self.ids[step["tool"]]]
            each = step.get("each")
            if step.get("args") or each is not None:
                row.append({k: _short_ref(v, positions) for k, v in step.get("args", {}).items()})
            if each is not None:
                row.append(_short_ref(each, positions))
            rows.append(row)
        out = document["output"]
        output = [positions[out["source"]]]
        where = out.get("where")
        if out.get("select") is not None or where:
            output.append(out.get("select"))
        if where:
            output.append([where["field"], where["op"], where["value"]])
        request = {"v": self.tag, "s": rows}
        if output != [len(rows) - 1]:
            request["o"] = output
        if "concurrency" in document:
            request["c"] = document["concurrency"]
        return deepcopy(request)

    def expand(self, request):
        _require(type(request) is dict and not request.keys() - {"v", "s", "o", "c"})
        if request.get("v") != self.tag:
            raise ToolplanError("stale_catalog", "Refresh task capabilities")
        try:
            _require(len(_json(request).encode()) <= 65536)
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise ToolplanError("invalid_plan", "Invalid compact plan") from exc
        rows = request.get("s")
        _require(type(rows) is list and 1 <= len(rows) <= 64)
        steps = []
        for i, row in enumerate(rows):
            _require(type(row) is list and 1 <= len(row) <= 3)
            tool = self.names[_index(row[0], len(self.names))]
            step = {"id": f"s{i}", "tool": tool}
            if len(row) >= 2:
                _require(type(row[1]) is dict and all(type(k) is str for k in row[1]))
                step["args"] = {k: _expand_ref(v, len(rows)) for k, v in row[1].items()}
            if len(row) == 3:
                _require(type(row[2]) in (list, str))
                step["each"] = _expand_ref(row[2], len(rows))
            steps.append(step)
        spec = request.get("o", [len(rows) - 1])
        _require(type(spec) is list and 1 <= len(spec) <= 3)
        output = {"source": f"s{_index(spec[0], len(rows))}"}
        if len(spec) >= 2 and spec[1] is not None:
            output["select"] = spec[1]
        if len(spec) == 3:
            predicate = spec[2]
            _require(type(predicate) is list and len(predicate) == 3)
            output["where"] = dict(zip(("field", "op", "value"), predicate, strict=True))
        doc = {"version": "1", "steps": steps, "output": output}
        if "c" in request:
            doc["concurrency"] = request["c"]
        return doc
