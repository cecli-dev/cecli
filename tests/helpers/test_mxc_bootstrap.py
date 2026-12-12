"""Tests for downloading MXC executor binaries from the npm archive."""

import base64
import hashlib
import io
import os
import ssl
import tarfile

import pytest

from cecli.helpers.mxc import bootstrap
from cecli.helpers.mxc.config import MxcConfig
from cecli.helpers.mxc.errors import MxcError


def enabled_config(**overrides):
    values = {
        "enabled": True,
        "executable": None,
        "request": {"version": "1.0.0"},
        "request_path": None,
        "bootstrap": True,
        "version": None,
    }
    values.update(overrides)

    return MxcConfig(**values)


def make_tarball(tmp_path, member="package/bin/x64/lxc-exec", content=b"#!/bin/sh\nexit 0\n"):
    archive = tmp_path / "mxc-sdk.tgz"

    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(content)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(content))

    return str(archive)


def test_disabled_config_does_not_touch_the_network(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("registry should not be queried")

    monkeypatch.setattr(bootstrap, "_registry_metadata", fail)

    assert bootstrap.ensure_executor_from_security_config({"mxc": {"enabled": False}}) is None
    assert bootstrap.ensure_executor_from_security_config({}) is None


def test_executor_on_path_is_reused(monkeypatch):
    monkeypatch.setattr(bootstrap, "find_executor", lambda explicit: "/usr/bin/lxc-exec")

    assert bootstrap.ensure_executor(enabled_config()) == "/usr/bin/lxc-exec"


def test_explicit_executable_is_used(monkeypatch):
    monkeypatch.setattr(bootstrap, "find_executor", lambda explicit: explicit)

    assert bootstrap.ensure_executor(enabled_config(executable="/opt/custom")) == "/opt/custom"


def test_missing_executor_without_bootstrap_raises_guidance(monkeypatch):
    def missing(explicit):
        raise MxcError("missing")

    monkeypatch.setattr(bootstrap, "find_executor", missing)
    monkeypatch.setattr(bootstrap, "executor_name", lambda: "lxc-exec")

    with pytest.raises(MxcError, match="Automatic download is disabled"):
        bootstrap.ensure_executor(enabled_config(bootstrap=False))


def test_download_extracts_only_the_executor(tmp_path, monkeypatch):
    archive = make_tarball(tmp_path)

    def missing(explicit):
        raise MxcError("missing")

    monkeypatch.setattr(bootstrap, "find_executor", missing)
    monkeypatch.setattr(bootstrap, "executor_name", lambda: "lxc-exec")
    monkeypatch.setattr(bootstrap, "executor_arch", lambda: "x64")
    monkeypatch.setattr(bootstrap, "cache_path", lambda name=None: str(tmp_path / "lxc-exec"))
    monkeypatch.setattr(bootstrap.platform, "system", lambda: "Linux")
    monkeypatch.setattr(bootstrap.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(
        bootstrap,
        "_registry_metadata",
        lambda version: {
            "version": "1.2.0",
            "dist": {"tarball": "https://registry.npmjs.org/mxc.tgz", "integrity": "sha512-x"},
        },
    )
    monkeypatch.setattr(bootstrap, "_download", lambda url, integrity: archive)

    target = bootstrap.ensure_executor(enabled_config(version="1.2.0"))

    assert target == str(tmp_path / "lxc-exec")
    assert os.path.isfile(target)
    assert os.access(target, os.X_OK)
    assert open(target, "rb").read() == b"#!/bin/sh\nexit 0\n"


def test_archive_missing_member_raises(tmp_path, monkeypatch):
    archive = make_tarball(tmp_path, member="package/bin/x64/other")

    monkeypatch.setattr(bootstrap, "executor_name", lambda: "lxc-exec")

    with pytest.raises(MxcError, match="does not contain"):
        bootstrap._extract_executor(archive, "package/bin/x64/lxc-exec", str(tmp_path / "lxc-exec"))


def test_integrity_mismatch_removes_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap, "executor_name", lambda: "lxc-exec")
    archive = tmp_path / "mxc.tgz"
    archive.write_bytes(b"data")
    digest = hashlib.sha512(b"data").digest()
    good = "sha512-" + base64.b64encode(digest).decode("ascii")

    bootstrap._verify_integrity(str(archive), digest, good)
    assert archive.exists()

    with pytest.raises(MxcError, match="SHA-512"):
        bootstrap._verify_integrity(str(archive), digest, "sha512-AAAA")

    assert not archive.exists()


def test_macos_x64_is_rejected(monkeypatch):
    monkeypatch.setattr(bootstrap.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(bootstrap, "executor_arch", lambda: "x64")

    with pytest.raises(MxcError, match="macOS x64"):
        bootstrap._ensure_supported_platform()


def test_bootstrap_failure_is_reported_not_raised(monkeypatch):
    class FakeIO:
        def __init__(self):
            self.warnings = []

        def tool_warning(self, message):
            self.warnings.append(message)

    def missing(explicit):
        raise MxcError("missing")

    monkeypatch.setattr(bootstrap, "find_executor", missing)
    monkeypatch.setattr(bootstrap, "executor_name", lambda: "lxc-exec")
    io = FakeIO()

    result = bootstrap.ensure_executor_from_security_config(
        {
            "mxc": {
                "enabled": True,
                "bootstrap": False,
                "request": {"version": "1.0.0"},
            }
        },
        io=io,
    )

    assert result is None
    assert any("Automatic download is disabled" in warning for warning in io.warnings)


def test_download_refuses_untrusted_urls():
    with pytest.raises(MxcError, match="untrusted URL"):
        bootstrap._download("http://example.com/mxc.tgz", None)


def test_ssl_context_returns_a_context():
    import ssl

    assert isinstance(bootstrap._ssl_context(), ssl.SSLContext)


def test_open_url_retries_transient_tls_failures(monkeypatch):
    import urllib.error

    calls = []

    def fake_urlopen(request, timeout=None, context=None):
        calls.append(context)

        if len(calls) < 2:
            raise urllib.error.URLError(ssl.SSLError("unknown error (0x0)"))

        return "ok"

    monkeypatch.setattr(bootstrap, "urlopen", fake_urlopen)
    monkeypatch.setattr(bootstrap, "_ssl_context", lambda: "ctx")
    monkeypatch.setattr(bootstrap.time, "sleep", lambda seconds: None)

    assert bootstrap._open_url("request") == "ok"
    assert len(calls) == 2


def test_open_url_raises_after_retries_when_no_fallback(monkeypatch):
    import urllib.error

    def fake_urlopen(request, timeout=None, context=None):
        raise urllib.error.URLError(ssl.SSLError("unknown error (0x0)"))

    monkeypatch.setattr(bootstrap, "urlopen", fake_urlopen)
    monkeypatch.setattr(bootstrap, "_ssl_context", lambda: "ctx")
    monkeypatch.setattr(bootstrap, "_certifi_context", lambda: None)
    monkeypatch.setattr(bootstrap.time, "sleep", lambda seconds: None)

    with pytest.raises(urllib.error.URLError):
        bootstrap._open_url("request")
