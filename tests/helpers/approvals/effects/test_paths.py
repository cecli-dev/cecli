"""Tests for the approvals path catalog and classification helpers."""

from pathlib import Path

import pytest

from cecli.helpers.approvals.effects.model import (
    CREDENTIAL,
    HOME_FOLDER,
    MACHINE_WIDE,
    OTHER,
    OUTSIDE_WORKSPACE,
    PROJECT_ROOT,
    RAW_STORAGE,
    SYSTEM_TREE,
    TEMPORARY,
    EvalContext,
)
from cecli.helpers.approvals.effects.paths import (
    classify,
    glob_base,
    glob_reaches,
    is_credential,
    is_env_file,
    is_temporary,
    is_within,
    normalize_os,
    resolve_path,
)

LINUX = EvalContext(
    cwd=Path("/home/alice/project"),
    home=Path("/home/alice"),
    project_root=Path("/home/alice/project"),
    os_name="linux",
)
DARWIN = EvalContext(
    cwd=Path("/Users/alice/project"),
    home=Path("/Users/alice"),
    project_root=Path("/Users/alice/project"),
    os_name="darwin",
)
WINDOWS = EvalContext(
    cwd=Path("C:\\Users\\alice\\project"),
    home=Path("C:\\Users\\alice"),
    project_root=Path("C:\\Users\\alice\\project"),
    os_name="windows",
)


@pytest.mark.parametrize(
    "ctx,path,expected",
    [
        (LINUX, "/", SYSTEM_TREE),
        (LINUX, "/etc/passwd", SYSTEM_TREE),
        (LINUX, "/usr/bin/python3", SYSTEM_TREE),
        (LINUX, "/srv/app", SYSTEM_TREE),
        (LINUX, "/opt/tool", SYSTEM_TREE),
        (LINUX, "/var/tmp/build", TEMPORARY),
        (LINUX, "/tmp/x", TEMPORARY),
        (LINUX, "/dev/sda", RAW_STORAGE),
        (LINUX, "/proc/cpuinfo", RAW_STORAGE),
        (LINUX, "/sys/devices/x", RAW_STORAGE),
        (LINUX, "/home/alice", HOME_FOLDER),
        (LINUX, "/home/alice/Documents", HOME_FOLDER),
        (LINUX, "/home/alice/Documents/notes.md", HOME_FOLDER),
        (LINUX, "/home/alice/Downloads/file.zip", OUTSIDE_WORKSPACE),
        (LINUX, "/home/bob/secret", MACHINE_WIDE),
        (LINUX, "/media/usb/file", MACHINE_WIDE),
        (LINUX, "/mnt/data", MACHINE_WIDE),
        (LINUX, "/run/media/usb", MACHINE_WIDE),
        (LINUX, "/home/alice/project", PROJECT_ROOT),
        (LINUX, "/home/alice/project/src/main.py", OTHER),
        (DARWIN, "/", SYSTEM_TREE),
        (DARWIN, "/etc/passwd", SYSTEM_TREE),
        (DARWIN, "/Applications/Safari.app", SYSTEM_TREE),
        (DARWIN, "/Library/Preferences/x", SYSTEM_TREE),
        (DARWIN, "/System/Library/CoreServices", SYSTEM_TREE),
        (DARWIN, "/private/var/log/system.log", SYSTEM_TREE),
        (DARWIN, "/private/tmp/build", TEMPORARY),
        (DARWIN, "/cores/core.123", SYSTEM_TREE),
        (DARWIN, "/opt/homebrew/bin/brew", SYSTEM_TREE),
        (DARWIN, "/Volumes/External/photo.jpg", MACHINE_WIDE),
        (DARWIN, "/Users/alice", HOME_FOLDER),
        (DARWIN, "/Users/alice/Documents/x", HOME_FOLDER),
        (DARWIN, "/Users/alice/Downloads/x", OUTSIDE_WORKSPACE),
        (DARWIN, "/Users/bob/x", MACHINE_WIDE),
        (DARWIN, "/tmp/x", TEMPORARY),
        (DARWIN, "/dev/disk0", RAW_STORAGE),
        (DARWIN, "/Users/alice/project", PROJECT_ROOT),
        (DARWIN, "/Users/alice/project/a.py", OTHER),
        (WINDOWS, "C:\\Windows\\System32", SYSTEM_TREE),
        (WINDOWS, "C:\\Program Files\\App\\app.exe", SYSTEM_TREE),
        (WINDOWS, "C:\\Program Files (x86)\\App", SYSTEM_TREE),
        (WINDOWS, "C:\\ProgramData\\App\\config", SYSTEM_TREE),
        (WINDOWS, "C:\\Windows\\Temp\\x", TEMPORARY),
        (WINDOWS, "C:\\Users\\alice", HOME_FOLDER),
        (WINDOWS, "C:\\Users\\alice\\Documents\\a.docx", HOME_FOLDER),
        (WINDOWS, "C:\\Users\\alice\\Downloads\\a.zip", OUTSIDE_WORKSPACE),
        (WINDOWS, "C:\\Users\\bob\\x", MACHINE_WIDE),
        (WINDOWS, "C:\\Users\\alice\\project", PROJECT_ROOT),
        (WINDOWS, "C:\\Users\\alice\\project\\src\\main.py", OTHER),
        (WINDOWS, "D:\\data\\file", OTHER),
    ],
)
def test_classify_matrix(ctx, path, expected):
    assert classify(Path(path), ctx) == expected


@pytest.mark.parametrize(
    "path",
    [
        Path("/etc/ssl/private/server.pem"),
        Path("/home/alice/.ssh/id_rsa"),
        Path("/home/alice/project/.env"),
        Path("/tmp/.env"),
    ],
)
def test_credential_wins_over_other_classes(path):
    assert classify(path, LINUX) == CREDENTIAL


def test_public_key_is_not_credential():
    path = Path("/home/alice/.ssh/id_ed25519.pub")

    assert not is_credential(path)
    assert classify(path, LINUX) == OUTSIDE_WORKSPACE


@pytest.mark.parametrize(
    "path,expected",
    [
        (".env", True),
        ("~/.ssh/id_rsa", True),
        ("~/.ssh/id_ed25519", True),
        ("~/.aws/credentials", True),
        ("~/.gnupg/secring.gpg", True),
        ("~/.kube/config", True),
        ("~/.config/gcloud/application_default_credentials.json", True),
        (".pgpass", True),
        (".netrc", True),
        (".git-credentials", True),
        (".npmrc", True),
        (".pypirc", True),
        (".htpasswd", True),
        ("credentials.json", True),
        ("secrets.json", True),
        ("secrets.yaml", True),
        ("secrets.yml", True),
        ("kubeconfig", True),
        ("authorized_keys", True),
        ("known_hosts", True),
        ("server.pem", True),
        ("server.key", True),
        ("cert.p12", True),
        ("cert.pfx", True),
        ("service-account-prod.json", True),
        ("terraform.tfvars", True),
        ("prod.auto.tfvars", True),
        ("~/.ssh/id_rsa.pub", False),
        ("~/.ssh/id_ed25519.pub", False),
        ("README.md", False),
        ("src/main.py", False),
        (".env.example", False),
        ("config.pub", False),
    ],
)
def test_is_credential(path, expected):
    assert is_credential(Path(path)) is expected


@pytest.mark.parametrize(
    "path,expected",
    [
        (".env", True),
        (".env.local", True),
        (".env.production", True),
        ("prod.env", True),
        (".envrc", True),
        (".env.example", False),
        (".env.sample", False),
        (".env.template", False),
        (".env.dist", False),
        ("app.env.example", False),
        ("environment.txt", False),
        ("README.md", False),
    ],
)
def test_is_env_file(path, expected):
    assert is_env_file(Path(path)) is expected


@pytest.mark.parametrize(
    "text,cwd,ctx,glob_ok,expected",
    [
        ("~", LINUX.cwd, LINUX, False, LINUX.home),
        ("~/notes.txt", LINUX.cwd, LINUX, False, LINUX.home / "notes.txt"),
        ("./src/main.py", LINUX.cwd, LINUX, False, LINUX.cwd / "src/main.py"),
        ("src/main.py", LINUX.cwd, LINUX, False, LINUX.cwd / "src/main.py"),
        ("/etc/hosts", LINUX.cwd, LINUX, False, Path("/etc/hosts")),
        ("*.py", LINUX.cwd, LINUX, False, None),
        ("*.py", LINUX.cwd, LINUX, True, LINUX.cwd),
        ("~/*", LINUX.cwd, LINUX, True, LINUX.home),
        ("~/*.txt", LINUX.cwd, LINUX, True, LINUX.home),
        ("/etc/*.conf", LINUX.cwd, LINUX, True, Path("/etc")),
        ("a/**/b*", LINUX.cwd, LINUX, True, LINUX.cwd / "a"),
        ("./*", LINUX.cwd, LINUX, True, LINUX.cwd),
        ("$(rm -rf /)", LINUX.cwd, LINUX, True, None),
        ("`id`", LINUX.cwd, LINUX, True, None),
        ("", LINUX.cwd, LINUX, True, None),
    ],
)
def test_resolve_path(text, cwd, ctx, glob_ok, expected):
    assert resolve_path(text, cwd, ctx, glob_ok=glob_ok) == expected


@pytest.mark.parametrize(
    "pattern,expected",
    [
        ("~/*", "~"),
        ("~/Documents/*.md", "~/Documents"),
        ("/etc/*", "/etc"),
        ("/*", "/"),
        ("./*", "."),
        ("a/**/b*", "a"),
        ("*", "."),
        ("a/b.txt", "a/b.txt"),
        ("/etc/passwd", "/etc/passwd"),
    ],
)
def test_glob_base(pattern, expected):
    assert glob_base(pattern) == expected


@pytest.mark.parametrize(
    "pattern,target,ctx,expected",
    [
        ("/*", Path("/etc/passwd"), LINUX, True),
        ("/etc/*", Path("/etc/passwd"), LINUX, True),
        ("/etc/*", Path("/usr/bin/python"), LINUX, False),
        ("~/Documents/*", LINUX.home / "Documents/a", LINUX, True),
        ("~/*", LINUX.home / "Documents/a", LINUX, True),
        ("./*", LINUX.cwd / "src/main.py", LINUX, True),
        ("a/**/b*", LINUX.cwd / "a/x/y/b1", LINUX, True),
        ("a/**/b*", LINUX.cwd / "a/x/y/c1", LINUX, False),
        ("/etc/passwd", Path("/etc/passwd/backup"), LINUX, True),
        ("/etc/*", Path("/etc"), LINUX, True),
        ("/etc/passwd", Path("/etc/shadow"), LINUX, False),
        ("$(id)", Path("/etc/passwd"), LINUX, False),
        ("", Path("/etc/passwd"), LINUX, False),
        ("C:\\Users\\*", Path("C:\\Users\\alice\\x"), WINDOWS, True),
        ("C:\\Windows\\*", Path("C:\\Users\\alice"), WINDOWS, False),
    ],
)
def test_glob_reaches(pattern, target, ctx, expected):
    assert glob_reaches(pattern, target, ctx) is expected


@pytest.mark.parametrize(
    "path,expected",
    [
        (Path("/tmp/x"), True),
        (Path("/var/tmp/x"), True),
        (Path("/dev/shm/x"), True),
        (Path("/private/tmp/x"), True),
        (Path("C:\\Windows\\Temp\\x"), True),
        (Path("C:\\Temp\\x"), True),
        (Path("/home/alice/tmp"), False),
        (Path("/etc/tmp"), False),
        (Path("C:\\Users\\alice\\Temp"), False),
    ],
)
def test_is_temporary(path, expected):
    assert is_temporary(path) is expected


@pytest.mark.parametrize(
    "path,root,expected",
    [
        (Path("/etc/passwd"), Path("/etc"), True),
        (Path("/etcx/passwd"), Path("/etc"), False),
        (Path("/etc"), Path("/etc"), True),
        (Path("/etc/passwd"), Path("/"), True),
        (Path("C:\\Users\\alice\\x"), Path("C:\\Users"), True),
        (Path("C:\\Users\\alice"), Path("C:\\Users"), True),
        (Path("C:\\Usersx\\alice"), Path("C:\\Users"), False),
        (Path("/home/alice/../bob/x"), Path("/home/alice"), False),
        (Path("/home/alice/x"), Path("/home/alice/."), True),
    ],
)
def test_is_within(path, root, expected):
    assert is_within(path, root) is expected


@pytest.mark.parametrize(
    "name,expected",
    [
        ("linux", "linux"),
        ("Darwin", "darwin"),
        ("macOS", "darwin"),
        ("win32", "windows"),
        ("nt", "windows"),
        ("freebsd", "linux"),
    ],
)
def test_normalize_os(name, expected):
    assert normalize_os(name) == expected
