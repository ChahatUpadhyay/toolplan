"""Exercise the console parser without creating a model session."""

import json
from pathlib import Path
import sys

from jsonschema import Draft202012Validator
import pytest

from toolplan import __main__, cli, schema

ROOT = Path(__file__).resolve().parents[1]
SINGLE = ROOT / "examples/single.json"


def run_cli(monkeypatch, capsys, *args, error=None):
    monkeypatch.setattr(sys, "argv", ["toolplan", *map(str, args)])
    if error:
        with pytest.raises(SystemExit) as exit_info:
            __main__.main()
        assert exit_info.value.code == 1
        streams = capsys.readouterr()
        assert not streams.out
        record = json.loads(streams.err)
        Draft202012Validator(schema("error")).validate(record)
        assert record["error"]["code"] == error
        return record
    __main__.main()
    return json.loads(capsys.readouterr().out)


def test_registry_is_explicit_and_inspection_uses_snapshot(monkeypatch, capsys, tmp_path):
    path = tmp_path / "trusted.json"
    name = "toolplan.fixtures:inventory_get"
    register = ("register", "--read", name, "--out", path)
    assert run_cli(monkeypatch, capsys, *register)["registered"] == ["inventory_get"]
    run_cli(monkeypatch, capsys, *register, error="io_error")
    with monkeypatch.context() as patch:
        patch.setattr(cli, "_load", lambda *_: pytest.fail("inspection imported a provider"))
        for cmd in ("catalog", "validate", "explain"):
            values = [] if cmd == "catalog" else [SINGLE]
            assert run_cli(patch, capsys, cmd, *values, "--registry", path)
    result = run_cli(monkeypatch, capsys, "run", SINGLE, "--registry", path, "--trace")
    Draft202012Validator(schema("result")).validate(result)
    assert result["value"]["units"] == 4
    assert result["trace"][0]["calls"] == 1
    direct = run_cli(monkeypatch, capsys, "call", "inventory_get", "--args",
                     '{"sku": 5}', "--registry", path)
    assert result["value"] == direct
    assert direct == run_cli(monkeypatch, capsys, "run", SINGLE, "--value-only")
    edited = json.loads(path.read_bytes())
    edited["tools"][0]["binding"]["inputSchema"] = {}
    path.write_text(json.dumps(edited))
    run_cli(monkeypatch, capsys, "run", SINGLE, "--registry", path, error="invalid_binding")


@pytest.mark.parametrize("mode", ["native", "mcp", "mcp-plan", "http", "http-plan", "v3"])
def test_unknown_version_precedes_all_setup(mode, monkeypatch, capsys, tmp_path):
    path = tmp_path / "unknown.json"
    path.write_text('{"version":"4"}')
    def denied(*a, **kw):
        pytest.fail("provider setup")
    for name in ("registry", "_remote", "_load"):
        monkeypatch.setattr(cli, name, denied)
    run_cli(monkeypatch, capsys, "run", path, "--mode", mode, error="unsupported_version")


def test_cli_version_and_profile_boundaries(monkeypatch, capsys, tmp_path):
    path = ROOT / "examples/reuse.json"
    run_cli(monkeypatch, capsys, "run", path, "--strict", error="unsupported_version")
    assert run_cli(monkeypatch, capsys, "validate", SINGLE, "--strict")["valid"]
    output = run_cli(monkeypatch, capsys, "explain", path, "--mode", "v3")
    assert output["stages"][0][0]["reuseAllowed"]
    missing = tmp_path / "never-opened.sqlite"
    records = ROOT / "examples/records.json"
    info = run_cli(monkeypatch, capsys, "explain", records, "--database", missing)
    assert info["stages"][0][0]["logicalCalls"] == 40 and not missing.exists()
    run_cli(monkeypatch, capsys, "run", path, "--database", missing, error="invalid_arguments")
    run_cli(monkeypatch, capsys, "call", "inventory_get", "--args", '{"sku":false}',
            error="invalid_arguments")
    for raw in ('{"version":"7","version":"1"}', '{"x":NaN}', '[]'):
        bad = tmp_path / "bad.json"
        bad.write_text(raw)
        run_cli(monkeypatch, capsys, "validate", bad, error="invalid_plan")


def test_versioned_cli_receipts_match_schema(monkeypatch, capsys):
    for mode in ("native", "v3", "http", "http-plan"):
        data = run_cli(monkeypatch, capsys, "run", SINGLE, "--mode", mode)
        Draft202012Validator(schema("result")).validate(data)
        assert data["value"]["units"] == 4
        if mode.startswith("http"):
            assert data["requests"]["tools/call"] == 1
