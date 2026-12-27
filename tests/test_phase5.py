"""The diagnostic CLI records failures and protects earlier evidence."""
import json
import os
from types import SimpleNamespace

import pytest

from scale import phase5
from scale.provenance import fingerprint


def test_capture_snapshot_and_preserve_first_failure(tmp_path, monkeypatch):
    async def fail(*, progress):
        progress({"active": "offline"})
        raise ValueError("private provider information")

    monkeypatch.setattr(phase5, "import_module", lambda _: SimpleNamespace(capture=fail))
    output = tmp_path / "record.json"
    with pytest.raises(ValueError):
        phase5.run("checkout", output)
    result = json.loads(output.read_bytes())
    assert result["status"] == "failed" and result["error"] == "ValueError"
    assert result["candidate_source_id"] == fingerprint(result["candidate_source"])
    assert result["result"]["active"] == "offline" and "private provider" not in output.read_text()
    with pytest.raises(FileExistsError):
        phase5.run("checkout", output)
    assert result == json.loads(output.read_bytes())


def test_success_does_not_reset_unrelated_environment(tmp_path, monkeypatch):
    class Guarded(dict):
        def clear(self):
            pytest.fail("Resetting the whole environment can erase Git configuration")

    async def example(*, progress):
        assert os.environ["TIKTOKEN_CACHE_DIR"]
        return {"ok": True}

    monkeypatch.setattr(phase5, "import_module", lambda _: SimpleNamespace(capture=example))
    before = dict(os.environ, GIT_CONFIG_VALUE_0="")
    monkeypatch.setattr(os, "environ", Guarded(before))
    output = tmp_path / "sample.json"
    phase5.run("checkout", output)
    assert json.loads(output.read_bytes())["status"] == "complete" and os.environ == before
