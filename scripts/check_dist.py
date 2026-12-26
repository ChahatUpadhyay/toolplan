"""Check a built wheel and sdist in separate, empty environments outside the checkout."""

import argparse
import asyncio
from collections import Counter
from importlib import metadata, util
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import tomllib
import venv
import zipfile


def cli(*args, fails=False):
    exe = Path(sys.executable).with_name("toolplan.exe" if os.name == "nt" else "toolplan")
    proc = subprocess.run([exe, *args], capture_output=True, text=True, timeout=60)
    if fails:
        assert proc.returncode != 0, proc.stdout
        return json.loads(proc.stderr)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip() if args == ("--version",) else json.loads(proc.stdout)


async def installed(version, extra):
    # Runs under the installed interpreter with -I and an unrelated working directory.
    import toolplan
    from toolplan import Authorization, Limits, ReadPolicy, Toolplan, ToolplanError, schema

    package = Path(toolplan.__file__).resolve().parent
    assert package.is_relative_to(Path(sys.prefix).resolve()), package
    assert version == metadata.version("toolplan-runtime") and version in cli("--version")
    for name in ("pytest", "duckdb", "tiktoken"):
        assert util.find_spec(name) is None, name
    assert (util.find_spec("mcp") is not None) == extra
    example = package / "examples" / "inventory.json"
    expected = [5, 9, 18]
    if extra:
        for route, calls in (("mcp", 24), ("mcp-plan", 1), ("http", 24), ("http-plan", 1)):
            result = cli("run", example, "--mode", route)
            assert result["value"] == expected and result["operations"] == {"inventory_get": 24}
            assert result["protocol"] and result["requests"]["tools/call"] == calls
        return

    for name in ("plan", "binding", "result", "trace", "error", "explanation"):
        assert schema(name) == json.loads((package / "schemas" / f"{name}.json").read_bytes())
    assert cli("schema", "plan") == schema("plan")
    assert cli("validate", example)["legacy"]
    assert cli("explain", example)["stages"]
    assert cli("call", "inventory_get", "--args", '{"sku":5}')["units"] == 4
    registry = Path("tools.json")
    cli("register", "--read", "toolplan.fixtures:inventory_get", "--out", registry)
    assert cli("catalog", "--registry", registry)[0]["name"] == "inventory_get"
    assert cli("run", example, "--registry", registry, "--value-only") == expected
    assert cli("run", example, "--mode", "mcp", fails=True)["error"]["code"] == "missing_dependency"
    assert not cli("validate", example.with_name("single.json"))["legacy"]
    for route in ("native", "v3"):
        result = cli("run", example, "--mode", route)
        assert result["value"] == expected and result["operations"] == {"inventory_get": 24}

    seen = []

    def double(number: int) -> int:
        seen.append(number)
        return number * 2

    app = Toolplan(authorization=Authorization(
        "install-test", {"double"}, "numbers", "v1", lambda _, name, args: args["number"] <= 7),
        limits=Limits(max_attempts=2))
    app.register(double, read_only=True, policy=ReadPolicy("demo"))
    plan = {"version": "1", "steps": [{"id": "d", "tool": "double",
            "each": [2, 5, 2], "args": {"number": "$item"}}], "output": {"source": "d"}}
    app.validate(plan)
    app.explain(plan)
    invalid = dict(plan, version="999")
    try:
        await app.run(invalid)
    except ToolplanError:
        pass
    else:
        raise AssertionError("Unsupported version accepted")
    assert not seen
    result = await app.run(plan)
    assert result.report.attempts == 2 and result.report.outcomes == ("completed",)
    assert result.report.returned_bytes == 3 and "report" not in result.to_dict()
    assert result.decisions[0].reason == "no_profile"
    scope = dict(provider="local", version="1", permissions="numbers")
    selector = toolplan.RouteSelector.calibration(**scope)
    host = dict(authorization=Authorization("test", {"double"}, "nums", "v1", lambda *_: True))
    capture = Toolplan(**host, selector=selector).register(double, read_only=True)
    for _ in range(3):
        await capture.run(plan, route="scalar")
    bundle = toolplan.FrozenProfiles.from_dict(selector.freeze().to_dict())
    serving = toolplan.RouteSelector.serving(**scope, profiles=bundle)
    held = await Toolplan(**host, selector=serving).register(double, read_only=True).run(plan)
    assert held.decisions[0].reason == "profile" and held.value == result.value
    assert result.value == [4, 10, 4] and result.operations == {"double": 3}
    assert Counter(seen) == Counter([2, 5] + [2, 5, 2] * 4)
    assert await app.call("double", number=7) == 14
    async with app.session({"double"}, pages=toolplan.PageLimits(max_items=2)) as session:
        compact = session.compact(plan)
        assert session.expand(compact)["steps"][0]["args"] == {"number": "$item"}
        first = await session.run(compact)
        assert first["truncated"] and session.last_report.attempts == 2
        last = session.page(first["next"])
        assert first["value"] + last["value"] == result.value and not last["truncated"]
        assert (await session.call("double", number=7))["value"] == 14
    try:
        await app.call("double", number=8)
    except ToolplanError as exc:
        assert exc.code == "access_denied" and exc.report.attempts == 0
    else:
        raise AssertionError("Disallowed literal reached the provider")
    bad = Path("bad.json")
    bad.write_text(json.dumps(invalid), encoding="utf-8")
    assert cli("run", bad, fails=True)["error"]["code"] == "unsupported_version"


def check_artifact(path, version, wheelhouse):
    print(f"Checking {path.name}", flush=True)
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    else:
        with tarfile.open(path) as t:
            names = [n.partition("/")[2] for n in t.getnames()]
    assert "toolplan/__init__.py" in names
    assert not any(n.startswith(("scale/", "tests/", "evidence/", "results/", ".")) for n in names)

    with TemporaryDirectory(prefix="toolplan-install-") as temp:
        env = dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1", PYTHONNOUSERSITE="1")
        for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
            env.pop(key, None)
        home = Path(temp) / "env"
        venv.create(home, with_pip=True)
        python = home / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if wheelhouse:
            env.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=wheelhouse.as_uri())
        for extra in ("", "[mcp]"):
            requirement = f"toolplan-runtime{extra} @ {path.as_uri()}"
            commands = [
                ["-m", "pip", "install", "--no-cache-dir", "-q", requirement],
                ["-m", "pip", "check"],
                ["-I", str(Path(__file__).resolve()), "--installed", version, extra],
            ]
            for cmd in commands:
                subprocess.run([python, *cmd], check=True, cwd=temp, env=env, timeout=240)
        print(f"{path.name} passed core, SDK, CLI, stdio, whole-plan and HTTP checks.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--wheelhouse", type=Path, help="Use only pre-downloaded dependency wheels")
    args = parser.parse_args()
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text("utf-8"))
    version = project["project"]["version"]
    wheelhouse = args.wheelhouse.resolve(strict=True) if args.wheelhouse else None
    for suffix in ("-py3-none-any.whl", ".tar.gz"):
        artifact = args.dist / f"toolplan_runtime-{version}{suffix}"
        check_artifact(artifact.resolve(strict=True), version, wheelhouse)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O to enable the distribution checks")
    if sys.argv[1:2] == ["--installed"]:
        asyncio.run(installed(sys.argv[2], bool(sys.argv[3])))
    else:
        main()
