import hashlib
import io
import os
from pathlib import Path

import pytest
import tiktoken.load
from tiktoken_ext import openai_public

from scale import token_cache as cache


def test_pin_matches_installed_encoding(monkeypatch):
    seen = []

    def capture(url, *, expected_hash):
        seen.append((url, expected_hash))
        return {}

    monkeypatch.setattr(openai_public, "load_tiktoken_bpe", capture)
    openai_public.o200k_base()
    assert seen == [(cache.URL, cache.SHA256)]
    assert cache.KEY == "fb374d419588a4632f3f557e76b4b70aebbca790"


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cache, "gettempdir", lambda: str(tmp_path))
    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    monkeypatch.delenv("DATA_GYM_CACHE_DIR", raising=False)
    monkeypatch.setattr(cache, "urlopen", lambda *a, **kw: pytest.fail("unexpected download"))
    monkeypatch.setattr(cache, "SHA256", hashlib.sha256(b"valid").hexdigest())
    monkeypatch.setattr(cache, "SIZE", 5)
    source = tmp_path / "data-gym-cache"
    source.mkdir()
    return source / cache.KEY


def test_prime_from_default_then_verify_without_source(local, capsys):
    local.write_bytes(b"valid")
    assert cache.main([]) == 0
    target = Path(capsys.readouterr().out.strip())
    assert target == Path.cwd() / ".scratch/tokenizer"
    assert (target / cache.KEY).read_bytes() == local.read_bytes()
    local.unlink()
    assert cache.prepare() == target
    (target / cache.KEY).write_bytes(b"wrong")
    with pytest.raises(ValueError, match="SHA-256"):
        cache.prepare()


def test_missing_or_invalid_source_fails_before_pytest(local, monkeypatch, capsys):
    monkeypatch.setattr(pytest, "main", lambda argv: pytest.fail("preflight was skipped"))
    with pytest.raises(SystemExit) as missing:
        cache.main(["--pytest", "-q"])
    assert missing.value.code == 2
    assert "--download" in capsys.readouterr().err
    local.write_bytes(b"wrong")
    with pytest.raises(ValueError, match="SHA-256"):
        cache.prepare()
    assert not cache.DEFAULT_DIR.exists()
    assert local.read_bytes() == b"wrong"


def test_explicit_download_checks_before_replacing_cache(local, monkeypatch):
    target = cache.DEFAULT_DIR / cache.KEY
    target.parent.mkdir(parents=True)
    target.write_bytes(b"stale")
    payload = b"wrong"

    def download(url, *, timeout):
        assert url == cache.URL and timeout > 0
        return io.BytesIO(payload)

    monkeypatch.setattr(cache, "urlopen", download)
    with pytest.raises(ValueError, match="SHA-256"):
        cache.prepare(download=True)
    assert target.read_bytes() == b"stale"
    payload = b"valid"
    assert cache.main(["--download"]) == 0
    assert target.read_bytes() == b"valid"
    assert list(target.parent.iterdir()) == [target]


def test_pytest_uses_verified_cache_and_blocks_auto_download(local, monkeypatch):
    local.write_bytes(b"valid")
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(local.parent))

    def run(argv):
        assert argv == ["-q", "tests"]
        assert Path(os.environ["TIKTOKEN_CACHE_DIR"]) == cache.DEFAULT_DIR.resolve()
        assert tiktoken.load.read_file_cached(cache.URL, cache.SHA256) == b"valid"
        with pytest.raises(RuntimeError, match="Offline tokenizer cache miss"):
            tiktoken.load.read_file_cached("https://example.invalid/uncached")
        return 5

    monkeypatch.setattr(pytest, "main", run)
    assert cache.main(["--pytest", "-q", "tests"]) == 5
    assert os.environ["TIKTOKEN_CACHE_DIR"] == str(local.parent)
