#!/usr/bin/env python3
"""Create the local Python runtime used by the Tauri shell.

The runtime is a normal venv under ``desktop/.runtime``. Installing cecli into
it lets the desktop app start both the bridge and the agent from one
interpreter, without requiring cecli on PATH.

The install prefers a uv that supports the flags the packaged app uses
(``--managed-python`` and ``--native-tls`` landed in uv 0.5.0), taking an
explicit ``--uv`` path, the staged sidecar under ``src-tauri/binaries``, or uv
on PATH, in that order. Without a qualifying uv it falls back to pip. The venv
records which spec and installer produced it, so switching cecli versions or
swapping the installer reinstalls instead of reusing stale metadata.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "desktop" / ".runtime" / "venv"
BINARIES = ROOT / "desktop" / "src-tauri" / "binaries"
STATE_NAME = "cecli-runtime.json"

# Keep in sync with MIN_UV_VERSION in src-tauri/src/main.rs.
MIN_UV_VERSION = (0, 5, 0)


def main() -> int:
    parser = argparse.ArgumentParser(description="Install the desktop Python runtime")
    parser.add_argument("--venv", type=Path, default=RUNTIME, help="target venv directory")
    parser.add_argument(
        "--project",
        type=Path,
        default=ROOT,
        help="cecli project to install (default: repository root)",
    )
    parser.add_argument(
        "--spec",
        default=None,
        help="install a published spec such as cecli-dev==1.12.2 instead of the checkout",
    )
    parser.add_argument("--uv", type=Path, default=None, help="explicit uv executable")
    parser.add_argument(
        "--reinstall",
        action="store_true",
        help="force uv to reinstall files even when the spec is unchanged",
    )
    args = parser.parse_args()

    target = args.venv.resolve()
    python = venv_python(target)
    if not python.exists():
        print(f"creating {target}")
        venv.EnvBuilder(with_pip=True, clear=False).create(target)

    spec = args.spec or str(args.project.resolve())
    uv = resolve_uv(args.uv)
    version = None if uv is None else format_version(uv_version(uv))
    installer = "pip" if uv is None else f"uv {version}"

    state = read_state(target)
    reinstall = args.reinstall or state.get("spec") != spec or state.get("installer") != installer

    if uv is None:
        print("no uv >= 0.5.0 found; falling back to pip")
        install_with_pip(python, args.project, args.spec, reinstall)
        write_state(target, {"spec": spec, "installer": installer})
    else:
        print(f"installing with uv {version} from {uv}")
        install_with_uv(uv, python, args.project, args.spec, reinstall)
        write_state(target, {"spec": spec, "installer": installer})

    print(f"desktop runtime ready: {python}")
    return 0


def venv_python(target: Path) -> Path:
    """Return the interpreter path for a venv on this platform."""
    if os.name == "nt":
        return target / "Scripts" / "python.exe"
    return target / "bin" / "python"


def install_with_uv(
    uv: Path,
    python: Path,
    project: Path,
    spec: str | None,
    reinstall: bool,
) -> None:
    """Install cecli with uv, reinstalling when the requested spec changed."""
    command = [str(uv), "pip", "install", "--python", str(python), "--native-tls"]

    if reinstall:
        command.append("--reinstall")

    if spec is not None:
        command.append(spec)
    else:
        command.extend(["-e", str(project.resolve())])

    subprocess.run(command, check=True)


def install_with_pip(
    python: Path,
    project: Path,
    spec: str | None,
    reinstall: bool,
) -> None:
    """Install cecli with pip when uv is missing or too old."""
    subprocess.run([str(python), "-m", "pip", "install", "--upgrade", "pip"], check=True)

    if spec is not None:
        command = [str(python), "-m", "pip", "install", "--upgrade", spec]
    else:
        command = [
            str(python),
            "-m",
            "pip",
            "install",
            "--upgrade",
            "-e",
            str(project.resolve()),
        ]

    if reinstall:
        command.append("--force-reinstall")

    subprocess.run(command, check=True)


def resolve_uv(explicit: Path | None) -> Path | None:
    """Return the first uv that reports at least ``MIN_UV_VERSION``."""
    if explicit is not None:
        return validate_explicit_uv(explicit)

    for candidate in uv_candidates(None):
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue

        version = uv_version(candidate)
        if version is not None and version >= MIN_UV_VERSION:
            return candidate

    return None


def uv_candidates(explicit: Path | None):
    if explicit is not None:
        yield explicit.resolve()

    for staged in sorted(BINARIES.glob("uv-*")):
        yield staged

    on_path = shutil.which("uv")
    if on_path is not None:
        yield Path(on_path)


def uv_version(uv: Path) -> tuple[int, int, int] | None:
    """Parse the version from ``uv --version``, or None when it cannot run."""
    try:
        probe = subprocess.run([str(uv), "--version"], capture_output=True, text=True)
    except OSError:
        return None

    if probe.returncode != 0:
        return None

    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", probe.stdout)

    if match is None:
        return None

    major, minor, patch = match.groups()

    return int(major), int(minor), int(patch or 0)


def validate_explicit_uv(path: Path) -> Path:
    """Return an explicit ``--uv`` path, exiting when it cannot be used."""
    candidate = path.resolve()

    if not candidate.is_file():
        raise SystemExit(f"--uv {path}: no such file")

    if not os.access(candidate, os.X_OK):
        raise SystemExit(f"--uv {path}: not executable")

    version = uv_version(candidate)

    if version is None:
        raise SystemExit(f"--uv {path}: could not read its version")

    if version < MIN_UV_VERSION:
        raise SystemExit(
            f"--uv {path}: uv {format_version(version)} is older than "
            f"{format_version(MIN_UV_VERSION)}"
        )

    return candidate


def format_version(version: tuple[int, int, int] | None) -> str:
    if version is None:
        return "unknown"

    return ".".join(str(part) for part in version)


def read_state(target: Path) -> dict[str, str]:
    """Return the recorded spec/installer, tolerating a missing or corrupt file."""
    state_file = target / STATE_NAME

    if not state_file.is_file():
        return {}

    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

    if not isinstance(data, dict):
        return {}

    return data


def write_state(target: Path, state: dict[str, str]) -> None:
    (target / STATE_NAME).write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
