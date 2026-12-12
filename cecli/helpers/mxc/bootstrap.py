"""Download the MXC platform executor from the npm archive when missing.

MXC does not publish a Python package. Its npm SDK bundles one executor per
platform/architecture under ``package/bin/<arch>/``. This module fetches that
archive and extracts only the executor cecli needs into ``~/.cecli/mxc``.
"""

import base64
import hashlib
import hmac
import json
import os
import platform
import shutil
import ssl
import sys
import tarfile
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote as url_quote
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .config import load_security_config, parse_mxc_config
from .errors import MxcError
from .executor import (
    cache_path,
    cache_root,
    executor_arch,
    executor_missing_message,
    executor_name,
    find_executor,
)

_PACKAGE = "@microsoft/mxc-sdk"
_REGISTRY = "https://registry.npmjs.org/@microsoft/mxc-sdk"
_USER_AGENT = "cecli-mxc-bootstrap"
_DEFAULT_TIMEOUT = 60.0
_MAX_TARBALL_BYTES = 200 * 1024 * 1024
_ATTEMPTS = 3
_RETRY_DELAY = 0.5
_ALLOWED_HOSTS = {"registry.npmjs.org", "registry.npmjs.com"}


def ensure_executor_from_security_config(security_config, io=None, verbose=False):
    """Bootstrap MXC for a security-config mapping or JSON string.

    Returns the executor path, or ``None`` when MXC is disabled. Errors are
    reported through ``io`` and swallowed so startup continues; command-time
    validation still fails closed.
    """
    try:
        config = parse_mxc_config(load_security_config(security_config))
    except MxcError as exc:
        _warn(io, f"MXC configuration error: {exc}")
        return None

    if config is None:
        return None

    try:
        return ensure_executor(config, io=io, verbose=verbose)
    except MxcError as exc:
        _warn(io, str(exc))
        return None


def ensure_executor(config, io=None, verbose=False):
    """Return an executor path, downloading it from npm when needed."""
    if config is None or not config.enabled:
        return None

    if config.executable:
        return find_executor(config.executable)

    try:
        return find_executor(None)
    except MxcError:
        pass

    name = executor_name()

    if not config.bootstrap:
        raise MxcError(
            executor_missing_message(name) + " Automatic download is disabled by "
            "mxc.bootstrap: false."
        )

    _ensure_supported_platform()

    target = cache_path(name)
    version = config.version

    _message(io, f"MXC executor not found; downloading {name} from the npm archive...")

    metadata = _registry_metadata(version)
    dist = metadata.get("dist") or {}
    tarball_url = dist.get("tarball")
    integrity = dist.get("integrity")
    resolved_version = metadata.get("version") or version or "latest"

    if not tarball_url:
        raise MxcError(_with_guidance("registry metadata is missing dist.tarball", name))

    archive = _download(tarball_url, integrity)

    try:
        _extract_executor(archive, f"package/bin/{executor_arch()}/{name}", target)
    finally:
        _remove(archive)

    if verbose:
        _message(io, f"MXC {name} {resolved_version} installed at {target}")
    else:
        _message(io, f"MXC executor installed at {target}")

    return target


def _registry_metadata(version):
    endpoint = f"{_REGISTRY}/{url_quote(version, safe='')}" if version else f"{_REGISTRY}/latest"
    request = Request(endpoint, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})

    try:
        with _open_url(request) as response:
            metadata = json.load(response)
    except Exception as exc:
        raise MxcError(
            _with_guidance(f"could not read npm registry metadata ({exc})", executor_name())
        ) from None

    if not isinstance(metadata, dict):
        raise MxcError(
            _with_guidance("npm registry returned an unexpected response", executor_name())
        )

    return metadata


def _download(url, integrity):
    parsed = urlparse(url)

    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HOSTS:
        raise MxcError(
            _with_guidance(f"refusing to download from untrusted URL {url!r}", executor_name())
        )

    os.makedirs(os.path.join(cache_root(), ".downloads"), exist_ok=True)
    descriptor, path = tempfile.mkstemp(dir=os.path.join(cache_root(), ".downloads"), suffix=".tgz")
    hasher = hashlib.sha512()
    total = 0

    try:
        request = Request(url, headers={"User-Agent": _USER_AGENT})

        with _open_url(request) as response, os.fdopen(descriptor, "wb") as handle:
            while True:
                chunk = response.read(1024 * 1024)

                if not chunk:
                    break

                total += len(chunk)

                if total > _MAX_TARBALL_BYTES:
                    raise MxcError(
                        _with_guidance("npm archive exceeded the download size limit", "")
                    )

                hasher.update(chunk)
                handle.write(chunk)
    except MxcError:
        _remove(path)
        raise
    except Exception as exc:
        _remove(path)
        raise MxcError(
            _with_guidance(f"could not download the npm archive ({exc})", executor_name())
        ) from None

    _verify_integrity(path, hasher.digest(), integrity)

    return path


def _verify_integrity(path, digest, integrity):
    if not integrity:
        _remove(path)
        raise MxcError(
            _with_guidance("registry metadata is missing dist.integrity", executor_name())
        )

    algorithm, _, expected = integrity.partition("-")

    if algorithm != "sha512" or not expected:
        _remove(path)
        raise MxcError(
            _with_guidance(f"unsupported archive integrity {integrity!r}", executor_name())
        )

    actual = base64.b64encode(digest).decode("ascii")

    if not hmac.compare_digest(actual, expected):
        _remove(path)
        raise MxcError(
            _with_guidance("downloaded archive failed SHA-512 verification", executor_name())
        )


def _extract_executor(archive, member_name, target):
    target_dir = os.path.dirname(target)
    os.makedirs(target_dir, exist_ok=True)
    descriptor, temp_path = tempfile.mkstemp(dir=target_dir, prefix=".mxc-download-")
    os.close(descriptor)

    try:
        with tarfile.open(archive, "r:gz") as tar:
            try:
                member = tar.getmember(member_name)
            except KeyError:
                raise MxcError(
                    _with_guidance(
                        f"archive does not contain {member_name} for this platform",
                        executor_name(),
                    )
                ) from None

            if not member.isfile():
                raise MxcError(
                    _with_guidance(f"archive member {member_name} is not a file", executor_name())
                )

            source = tar.extractfile(member)

            if source is None:
                raise MxcError(
                    _with_guidance(
                        f"could not read {member_name} from the archive", executor_name()
                    )
                )

            with source, open(temp_path, "wb") as destination:
                shutil.copyfileobj(source, destination)

        os.chmod(temp_path, 0o755)
        os.replace(temp_path, target)
    except MxcError:
        _remove(temp_path)
        raise
    except Exception as exc:
        _remove(temp_path)
        raise MxcError(
            _with_guidance(f"could not extract {member_name} ({exc})", executor_name())
        ) from None


def _ensure_supported_platform():
    if platform.system() == "Darwin" and executor_arch() == "x64":
        raise MxcError(
            "MXC does not publish a macOS x64 executor. Use an Apple Silicon Mac, "
            "install your own executor, and set mxc.executable to its full path."
        )


def _open_url(request):
    """Open an HTTPS request, retrying transient TLS/connection failures."""
    context = _ssl_context()
    last_error = None

    for attempt in range(_ATTEMPTS):
        try:
            return urlopen(request, timeout=_DEFAULT_TIMEOUT, context=context)
        except HTTPError:
            raise
        except (ssl.SSLError, URLError) as exc:
            last_error = exc

            if attempt + 1 < _ATTEMPTS:
                time.sleep(_RETRY_DELAY * (attempt + 1))

    fallback = _certifi_context()

    if fallback is None:
        raise last_error

    try:
        return urlopen(request, timeout=_DEFAULT_TIMEOUT, context=fallback)
    except Exception:
        raise last_error


def _ssl_context():
    """Build a TLS context from the OS trust store."""
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        return ssl.create_default_context()


def _certifi_context():
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return None


def _with_guidance(reason, name):
    name = name or executor_name()
    archive = f"https://registry.npmjs.org/{_PACKAGE}/-/mxc-sdk-<version>.tgz"

    return (
        f"MXC automatic setup failed: {reason}.\n"
        f"Manual options:\n"
        f"  - Install MXC from https://github.com/microsoft/mxc and put {name} on PATH.\n"
        f"  - Set mxc.executable to the full path of an existing {name}.\n"
        f"  - Or extract the npm archive yourself, for example:\n"
        f"      curl -L {archive} -o mxc-sdk.tgz\n"
        f"      tar -xzf mxc-sdk.tgz --strip-components=2 -C {cache_root()} package/bin\n"
        "  - If TLS errors persist, verify your system CA certificates are installed.\n"
        f"  - To disable this download attempt, set mxc.bootstrap: false."
    )


def _message(io, message):
    tool_output = getattr(io, "tool_output", None)

    if callable(tool_output):
        tool_output(message, type="tool-result")
    else:
        print(message, file=sys.stderr)


def _warn(io, message):
    tool_warning = getattr(io, "tool_warning", None)

    if callable(tool_warning):
        tool_warning(message)
        return

    tool_error = getattr(io, "tool_error", None)

    if callable(tool_error):
        tool_error(message)
        return

    print(message, file=sys.stderr)


def _remove(path):
    if not path:
        return

    try:
        os.unlink(path)
    except OSError:
        pass
