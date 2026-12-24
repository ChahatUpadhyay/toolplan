"""Host-side CLI adapters. A plan never supplies a Python import or server address."""

import json
import sys
from importlib import import_module
from pathlib import Path

from .bindings import _bind
from .demo import READS
from .fixtures import FUNCTIONS
from .sdk import (SCHEMAS, VERSION, ReadPolicy, Toolplan, ToolplanError,
                  check_version, execution_error, schema)


def commands(subparsers):
    register = subparsers.add_parser("register", help="snapshot trusted Python tools for later calls")
    register.add_argument("--read", action="append", default=[], metavar="MODULE:NAME")
    register.add_argument("--write", action="append", default=[], metavar="MODULE:NAME")
    register.add_argument("--out", type=Path, required=True, help="new registry file")
    subparsers.add_parser("schema", help="print a JSON Schema").add_argument("kind", choices=SCHEMAS)
    for cmd in ("catalog", "call", "validate", "explain", "run"):
        parser = subparsers.add_parser(cmd, help={
            "catalog": "print registered input schemas",
            "call": "execute one literal native call and return its value",
            "validate": "check a plan without dispatch",
            "explain": "inspect stages without dispatch",
            "run": "execute a JSON plan",
        }[cmd])
        parser.add_argument("--registry", type=Path, help="trusted registry file, otherwise demo tools")
        if cmd == "call":
            parser.add_argument("tool")
            parser.add_argument("--args", default="{}", help="JSON object of literal arguments")
        if cmd == "catalog":
            parser.add_argument("names", nargs="*")
        if cmd in ("validate", "explain", "run"):
            parser.add_argument("file", type=Path)
            parser.add_argument("--strict", action="store_true", help="require explicit plan version")
            parser.add_argument("--database", type=Path, help="use the v3 SQLite records profile")
        if cmd in ("validate", "explain"):
            parser.add_argument("--mode", choices=["native", "v3"], default="native")
        if cmd == "run":
            parser.add_argument("--mode", default="native",
                                choices=["native", "v3", "mcp", "mcp-plan", "http", "http-plan"])
            parser.add_argument("--repeat", type=int, default=1, help="repeat v3 demo reads")
            show = parser.add_mutually_exclusive_group()
            show.add_argument("--value-only", action="store_true", help="omit all host metadata")
            show.add_argument("--trace", action="store_true", help="include native dispatch decisions")


def parse_json(text, code):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def invalid(_):
        raise ValueError("Non-finite JSON number")

    try:
        return json.loads(text, object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, RecursionError) as exc:
        raise ToolplanError(code, str(exc)) from exc


def _load(target):
    try:
        module, name = target.split(":")
        if not name.isidentifier() or not all(part.isidentifier() for part in module.split(".")):
            raise ValueError("Expected MODULE:NAME")
        return getattr(import_module(module), name)
    except Exception as exc:
        raise ToolplanError("invalid_binding", f"Cannot load registered function {target!r}") from exc


def register(args):
    app, entries = Toolplan(), []
    for read, targets in ((True, args.read), (False, args.write)):
        for target in targets:
            fn = _load(target)
            app.register(fn, read_only=read)
            entries.append({"target": target, "binding": app.catalog([fn.__name__])[0]})
    if not entries:
        raise ToolplanError("invalid_binding", "Specify --read or --write")
    payload = {"version": VERSION, "tools": entries}
    with args.out.open("x", encoding="utf-8", newline="\n") as output:
        output.write(json.dumps(payload, indent=2, allow_nan=False) + "\n")
    return {"version": VERSION, "registered": [item["binding"]["name"] for item in entries]}


def registry(path, *, execute, strict=False, optimized=False):
    app = Toolplan(allow_legacy=not strict)
    if path is None:
        for fn in FUNCTIONS:
            read = fn.__name__ in READS
            app.register(fn, read_only=read, policy=ReadPolicy("demo") if read and optimized else None)
        return app
    snapshot = parse_json(path.read_text(encoding="utf-8-sig"), "invalid_binding")

    def unavailable(_):
        raise RuntimeError("Inspection bindings cannot execute")

    try:
        if snapshot["version"] != VERSION or not isinstance(snapshot["tools"], list):
            raise ValueError("Unknown registry format")
        for row in snapshot["tools"]:
            spec = row["binding"]
            name, read = spec["name"], spec["readOnly"]
            if type(read) is not bool:
                raise ValueError("Invalid readOnly")
            if execute:
                fn = _load(row["target"])
                app.register(fn, read_only=read)
            else:
                app.bind(_bind(name, unavailable, spec["inputSchema"], {name} if read else set()))
            if app.catalog([name])[0] != spec:
                raise ValueError("Binding schema changed")
    except Exception as exc:
        raise ToolplanError("invalid_binding", "Invalid or stale trusted registry") from exc
    return app


def _records(strict):
    def fetch(id: int):
        raise RuntimeError("Inspection binding cannot execute")

    return Toolplan(allow_legacy=not strict).register(
        fetch, read_only=True, policy=ReadPolicy("local-snapshot"))


async def _remote(mode, document):
    from .bridge import connect, connect_http, loopback
    from .demo import native, plan_tool, remote

    async def invoke(bridge):
        if mode.endswith("-plan"):
            app = Toolplan().register_mcp(bridge, allowed={"execute_plan"}, reads=set())
            result = await app.call("execute_plan", plan=document)
        else:
            result = await plan_tool(remote(bridge))(document)
        return {**result, "protocol": bridge.protocol, "requests": dict(bridge.counts)}

    if mode.startswith("http"):
        async with loopback([*FUNCTIONS, plan_tool(native())]) as url, connect_http(url) as client:
            return await invoke(client)
    async with connect(sys.executable, ["-m", "toolplan.server"]) as client:
        return await invoke(client)


async def dispatch(args):
    cmd = args.command
    if cmd == "schema":
        return schema(args.kind)
    if cmd == "register":
        return register(args)
    if cmd == "catalog":
        return registry(args.registry, execute=False).catalog(args.names or None)
    if cmd == "call":
        values = parse_json(args.args, "invalid_arguments")
        if not isinstance(values, dict):
            raise ToolplanError("invalid_arguments", "Expected a JSON object")
        return await registry(args.registry, execute=True).call(args.tool, **values)

    document = parse_json(args.file.read_text(encoding="utf-8-sig"), "invalid_plan")
    check_version(document, not args.strict)
    if args.registry and (args.database or args.mode != "native"):
        raise ToolplanError("invalid_binding", "Custom registries require the native profile")
    if cmd in ("validate", "explain"):
        app = _records(args.strict) if args.database else registry(
            args.registry, execute=False, optimized=args.mode == "v3")
        return app.validate(document) if cmd == "validate" else app.explain(document)
    if args.mode != "v3" and (args.database or args.repeat != 1):
        raise ToolplanError("invalid_arguments", "--database and --repeat require --mode v3")
    if args.mode != "native" and (args.registry or args.trace):
        raise ToolplanError("invalid_arguments", "--registry and --trace require native mode")
    if args.mode == "native":
        result = await registry(args.registry, execute=True).run(document)
        if args.value_only:
            return result.value
        data = result.to_dict(trace=args.trace)
        if "version" not in document and not args.trace:
            del data["version"]  # Preserve the unversioned v3 demo receipt.
        return data

    # Enforce the static demo contract before opening a process or network socket.
    if args.database:
        _records(args.strict).validate(document)
    else:
        registry(None, execute=False).validate(document)
    try:
        if args.mode == "v3":
            from .v3 import run_v3
            result = await run_v3(document, args.database, args.repeat)
        else:
            result = await _remote(args.mode, document)
    except (ModuleNotFoundError, ToolplanError):
        raise
    except Exception as exc:
        raise execution_error(exc) from exc
    if args.value_only:
        return result["value"]
    if "version" in document:
        result["version"] = VERSION
    return result
