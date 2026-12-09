#!/usr/bin/env python3
"""Download the static uv binary and stage it for Tauri's ``externalBin``.

The desktop app ships uv instead of a frozen Python tree: on first launch the
Rust shell asks uv to provide CPython 3.12 and install cecli into a writable
runtime directory, which keeps the installer small.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

desktop = Path(__file__).resolve().parents[1]
binaries = desktop / "src-tauri" / "binaries"

latest_url = "https://github.com/astral-sh/uv/releases/latest/download"
release_url = "https://github.com/astral-sh/uv/releases/download"

# Keep in sync with MIN_UV_VERSION in src-tauri/src/main.rs: the runtime setup
# passes --managed-python and --native-tls, which older uv releases reject.
MIN_UV_VERSION = (0, 5, 0)

uv_targets = {
    "x86_64-unknown-linux-gnu": "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu": "aarch64-unknown-linux-gnu",
    "x86_64-unknown-linux-musl": "x86_64-unknown-linux-musl",
    "aarch64-unknown-linux-musl": "aarch64-unknown-linux-musl",
    "x86_64-apple-darwin": "x86_64-apple-darwin",
    "aarch64-apple-darwin": "aarch64-apple-darwin",
    "x86_64-pc-windows-msvc": "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc": "aarch64-pc-windows-msvc",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage the uv sidecar")
    parser.add_argument("--triple", default=None, help="target triple (defaults to the Rust host)")
    parser.add_argument(
        "--version",
        default="latest",
        help="uv release tag, for example 0.13.7 (default: latest)",
    )
    parser.add_argument(
        "--min-version",
        default="0.5.0",
        help="minimum accepted uv version (default: 0.5.0)",
    )
    args = parser.parse_args(argv)

    host = None

    if args.triple is None:
        host = host_triple()
    else:
        try:
            host = host_triple()
        except (OSError, subprocess.CalledProcessError):
            host = None

    triple = args.triple or host
    asset = uv_targets.get(triple)

    if asset is None:
        print(f"no uv build for {triple}", file=sys.stderr)
        return 2

    windows = triple.endswith("windows-msvc")
    archive = f"uv-{asset}.zip" if windows else f"uv-{asset}.tar.gz"
    base = latest_url if args.version == "latest" else f"{release_url}/{args.version}"
    url = f"{base}/{archive}"

    binaries.mkdir(parents=True, exist_ok=True)
    suffix = ".exe" if windows else ""
    target = binaries / f"uv-{triple}{suffix}"

    print(f"downloading {url}", flush=True)

    with tempfile.TemporaryDirectory() as temp_dir:
        download = Path(temp_dir) / archive
        fetch(url, download)
        binary = extract(download, f"uv{suffix}", temp_dir)
        shutil.copy2(binary, target)

    if suffix == "":
        target.chmod(target.stat().st_mode | 0o111)

    verify_min_version(target, args.min_version, host is not None and triple == host)

    size = target.stat().st_size / (1024 * 1024)
    print(f"{target.name}: {size:.1f} MiB")
    return 0


def fetch(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "ce-underscore-build"})

    with urllib.request.urlopen(request) as response, destination.open("wb") as handle:
        shutil.copyfileobj(response, handle)


def extract(archive: Path, name: str, temp_dir: str) -> Path:
    """Extract the ``name`` entry from a uv release archive.

    Windows releases are zips with flat entries such as ``uv.exe`` while unix
    releases are tarballs nested under ``uv-<triple>/``, so members are matched
    on their basename instead of requiring a directory prefix.
    """
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            member = find_member(bundle.namelist(), name)
            bundle.extract(member, temp_dir)
            return Path(temp_dir) / member

    with tarfile.open(archive) as bundle:
        member = find_member(bundle.getnames(), name)
        bundle.extract(bundle.getmember(member), temp_dir, filter="data")
        return Path(temp_dir) / member


def host_triple() -> str:
    # Older rustc releases predate --print host-tuple.
    probe = subprocess.run(["rustc", "--print", "host-tuple"], capture_output=True, text=True)

    if probe.returncode == 0 and probe.stdout.strip():
        return probe.stdout.strip()

    verbose = subprocess.run(["rustc", "-Vv"], capture_output=True, text=True, check=True)

    for line in verbose.stdout.splitlines():
        if line.startswith("host:"):
            return line.split(":", 1)[1].strip()

    raise SystemExit("could not determine the Rust host triple; pass --triple")


def find_member(members: list[str], name: str) -> str:
    """Return the archive member whose basename matches ``name``.

    Raises FileNotFoundError listing the available members when nothing
    matches, so a bad release layout fails with a readable message instead of
    a bare StopIteration.
    """
    for member in members:
        if Path(member).name == name:
            return member

    listing = "\n".join(f"  {member}" for member in members)
    raise FileNotFoundError(f"{name} not found in uv archive; members:\n{listing}")


def verify_min_version(binary: Path, minimum: str, runnable: bool) -> None:
    """Fail when the staged uv cannot run the runtime setup flags."""
    if not runnable:
        print(f"skipping the uv version check for {binary.name}: not the host target")
        return

    probe = subprocess.run([str(binary), "--version"], capture_output=True, text=True)
    version = parse_version(probe.stdout)

    if probe.returncode != 0 or version is None:
        raise SystemExit(f"could not read the uv version from {binary}")

    minimum_version = parse_version(minimum)

    if minimum_version is None:
        raise SystemExit(f"could not parse the minimum uv version {minimum!r}")

    if version < minimum_version:
        raise SystemExit(
            f"uv {format_version(version)} is older than {minimum}; "
            "the runtime setup needs --managed-python and --native-tls"
        )

    print(f"uv {format_version(version)} >= {minimum}")


def parse_version(text: str) -> tuple[int, int, int] | None:
    """Parse ``uv 0.5.11 (hash date)`` or a bare ``0.5.11`` into a triple."""
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text)

    if match is None:
        return None

    return tuple(int(part) for part in match.groups())


def format_version(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


if __name__ == "__main__":
    raise SystemExit(main())
