"""The diagnostic CLI records failures and protects earlier evidence."""
import json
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
