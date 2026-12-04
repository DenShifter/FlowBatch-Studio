"""Model downloads when this computer's Python rejects the server certificate.

The network is replaced by fakes: an expired-certificate error on the default trust store, then a success
through certifi, through curl.exe, or a clear Russian message when nothing works.
"""
import ssl
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from flowbatch import local_tts
from flowbatch.local_tts import LocalVoiceError

PAYLOAD = b"model-bytes" * 100


class FakeResponse:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, size: int = -1) -> bytes:
        data, self._data = self._data, b""
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def expired_certificate() -> urllib.error.URLError:
    return urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate has expired (_ssl.c:1006)"))


def test_normal_download_needs_no_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=60, **kw: FakeResponse(PAYLOAD))
    target = tmp_path / "v5_ru.pt"
    local_tts._download("https://example.invalid/v5_ru.pt", target)
    assert target.read_bytes() == PAYLOAD


def test_expired_default_roots_are_retried_with_certifi(tmp_path, monkeypatch):
    contexts = []

    def fake_urlopen(url, timeout=60, context=None):
        contexts.append(context)
        if context is None:
            raise expired_certificate()
        return FakeResponse(PAYLOAD)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    target = tmp_path / "v5_ru.pt"
    local_tts._download("https://example.invalid/v5_ru.pt", target)
    assert target.read_bytes() == PAYLOAD
    assert isinstance(contexts[-1], ssl.SSLContext)  # the second attempt used an explicit (certifi) context


def test_curl_is_used_when_python_roots_fail_everywhere(tmp_path, monkeypatch):
    def fake_urlopen(url, timeout=60, context=None):
        raise expired_certificate()

    calls = []

    def fake_run(args, capture_output=True, text=True, timeout=None):
        calls.append(args)
        Path(args[args.index("-o") + 1]).write_bytes(PAYLOAD)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(local_tts, "_curl_executable", lambda: "curl.exe")
    monkeypatch.setattr(local_tts.subprocess, "run", fake_run)
    target = tmp_path / "v5_ru.pt"
    local_tts._download("https://example.invalid/v5_ru.pt", target)
    assert target.read_bytes() == PAYLOAD
    assert calls and calls[0][0] == "curl.exe" and "https://example.invalid/v5_ru.pt" in calls[0]
    assert not (tmp_path / "v5_ru.pt.part").exists()


def test_clear_message_when_no_way_to_verify_the_certificate(tmp_path, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=60, **kw: (_ for _ in ()).throw(expired_certificate()))
    monkeypatch.setattr(local_tts, "_curl_executable", lambda: None)
    with pytest.raises(LocalVoiceError, match="сертификат сайта не принят"):
        local_tts._download("https://example.invalid/v5_ru.pt", tmp_path / "v5_ru.pt")
    assert not (tmp_path / "v5_ru.pt").exists()


def test_ordinary_network_error_does_not_try_the_fallbacks(tmp_path, monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda url, timeout=60, **kw: (_ for _ in ()).throw(urllib.error.URLError("Network is unreachable")),
    )
    monkeypatch.setattr(local_tts, "_curl_executable", lambda: pytest.fail("curl must not run for a plain network error"))
    with pytest.raises(LocalVoiceError, match="Не удалось скачать v5_ru.pt"):
        local_tts._download("https://example.invalid/v5_ru.pt", tmp_path / "v5_ru.pt")
