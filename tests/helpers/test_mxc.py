"""Unit tests for the MXC integration helper."""

import json
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from cecli.helpers import mxc

REQUEST = {
    "version": "1.0.0",
    "containment": "bubblewrap",
    "filesystem": {
        "readwritePaths": ["{root}"],
        "readonlyPaths": ["/usr", "{root}/vendor"],
        "deniedPaths": [],
    },
    "network": {"egress": {"default": "deny"}},
    "process": {"env": ["A=1"], "timeout": 5000},
}


class DummyIO:
    def __init__(self):
        self.outputs = []

    def tool_output(self, message="", type=None, **kwargs):
        self.outputs.append(str(message))


class DummyCoder:
    def __init__(self, security_config=None, root="/repo"):
        self.security_config = security_config or {}
        self.root = root
        self.primary_root = root
        self.io = DummyIO()
        self.args = SimpleNamespace(command_prefix=None)

    def abs_root_path(self, path):
        import os

        return os.path.join(self.root, path)

    def local_agent_folder(self, path):
        return f".cecli/agents/test-agent/{path}"


def enabled_config(**overrides):
    section = {"enabled": True, "request": REQUEST}
    section.update(overrides)

    return {"mxc": section}


def test_disabled_and_absent_return_none():
    assert mxc.parse_mxc_config({}) is None
    assert mxc.parse_mxc_config({"mxc": {"enabled": False}}) is None
    assert mxc.parse_mxc_config(None) is None


def test_enabled_config_is_parsed():
    config = mxc.parse_mxc_config(enabled_config(executable="/opt/lxc-exec"))

    assert config.enabled is True
    assert config.executable == "/opt/lxc-exec"
    assert config.request == REQUEST
    assert config.request_path is None


def test_request_and_request_path_are_mutually_exclusive():
    with pytest.raises(mxc.MxcError):
        mxc.parse_mxc_config(enabled_config(request_path=".cecli/policy.json"))


def test_enabled_requires_a_request():
    with pytest.raises(mxc.MxcError):
        mxc.parse_mxc_config({"mxc": {"enabled": True}})


def test_bare_boolean_section_is_rejected():
    with pytest.raises(mxc.MxcError):
        mxc.parse_mxc_config({"mxc": True})


def test_detection_selects_platform_executor(monkeypatch):
    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mxc.executor.shutil, "which", lambda name: f"/usr/local/bin/{name}")

    assert mxc._find_executor(None) == "/usr/local/bin/lxc-exec"

    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Darwin")
    assert mxc._find_executor(None) == "/usr/local/bin/mxc-exec-mac"

    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Windows")
    assert mxc._find_executor(None) == "/usr/local/bin/wxc-exec.exe"


def test_explicit_executable_bypasses_detection(monkeypatch):
    def fail(name):
        raise AssertionError("should not probe")

    monkeypatch.setattr(mxc.executor.shutil, "which", fail)

    assert mxc._find_executor("/opt/custom-exec") == "/opt/custom-exec"


def test_missing_executor_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mxc.executor.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        mxc.executor,
        "cache_path",
        lambda name=None: str(tmp_path / "missing" / "lxc-exec"),
    )

    with pytest.raises(mxc.MxcError, match="not found on PATH"):
        mxc._find_executor(None)


def test_wrap_command_is_untouched_when_disabled():
    coder = DummyCoder()

    assert mxc.wrap_command(coder, "echo hi") == "echo hi"
    assert coder.io.outputs == []


def test_interactive_command_bypasses_mxc_with_notice():
    coder = DummyCoder(enabled_config())

    assert mxc.wrap_command(coder, "sudo ls", interactive=True) == "sudo ls"
    assert any("bypassed" in output for output in coder.io.outputs)


def test_injection_preserves_fields_and_defaults_cwd(monkeypatch):
    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Linux")
    runtime = mxc._Runtime(executable="/opt/lxc-exec", request=REQUEST, root="/repo")

    injected = mxc._inject_command(runtime.request, "echo hi", runtime.root)

    assert injected["process"]["commandLine"] == "/bin/sh -c " + shlex.quote("echo hi")
    assert injected["process"]["cwd"] == "/repo"
    assert injected["process"]["env"] == ["A=1"]
    assert injected["process"]["timeout"] == 5000
    assert injected["filesystem"] == REQUEST["filesystem"]
    assert injected["network"] == REQUEST["network"]
    assert injected["containment"] == "bubblewrap"


def test_injection_uses_cmd_exe_on_windows(monkeypatch):
    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Windows")

    injected = mxc._inject_command({"version": "1.0.0"}, "echo hi", "/repo")

    assert injected["process"]["commandLine"] == 'cmd.exe /s /c "echo hi"'
    assert injected["process"]["cwd"] == "/repo"


def test_injection_adds_env_to_default_environment():
    injected = mxc._inject_command({"version": "1.0.0"}, "ls", "/repo", env={"B": "2"})

    assert injected["process"]["env"] == ["B=2"]
    assert injected["process"]["inheritDefaultEnv"] is True


def test_injection_merges_env_with_request_env():
    request = {"version": "1.0.0", "process": {"env": ["A=1", "B=old"]}}

    injected = mxc._inject_command(request, "ls", "/repo", env={"B": "2"})

    assert injected["process"]["env"] == ["A=1", "B=2"]
    assert "inheritDefaultEnv" not in injected["process"]
    assert request["process"]["env"] == ["A=1", "B=old"]


def test_injection_respects_existing_cwd():
    request = {"version": "1.0.0", "process": {"cwd": "/elsewhere"}}

    injected = mxc._inject_command(request, "ls", "/repo")

    assert injected["process"]["cwd"] == "/elsewhere"


def test_root_substitution_only_replaces_token():
    value = {"paths": ["{root}/src"], "literal": "{not-root}", "number": 3}

    substituted = mxc._substitute_root(value, "/repo")

    assert substituted["paths"] == ["/repo/src"]
    assert substituted["literal"] == "{not-root}"
    assert substituted["number"] == 3


def test_validation_rejects_request_without_version(monkeypatch):
    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mxc.executor.shutil, "which", lambda name: "/usr/local/bin/lxc-exec")
    coder = DummyCoder({"mxc": {"enabled": True, "request": {"process": {}}}})

    with pytest.raises(mxc.MxcError, match="version"):
        mxc.validate_mxc_config(coder)


def test_validation_rejects_env_that_is_not_a_list(monkeypatch):
    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mxc.executor.shutil, "which", lambda name: "/usr/local/bin/lxc-exec")
    request = {"version": "1.0.0", "process": {"env": {"A": "1"}}}
    coder = DummyCoder({"mxc": {"enabled": True, "request": request}})

    with pytest.raises(mxc.MxcError, match="process.env"):
        mxc.validate_mxc_config(coder)


def test_request_path_is_resolved_against_primary_root(tmp_path, monkeypatch):
    policy = tmp_path / ".cecli" / "policy.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(json.dumps(REQUEST), encoding="utf-8")
    coder = DummyCoder(
        {"mxc": {"enabled": True, "request_path": ".cecli/policy.json"}},
        root=str(tmp_path),
    )

    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mxc.executor.shutil, "which", lambda name: "/usr/local/bin/lxc-exec")

    wrapped = mxc.wrap_command(coder, "echo hi")

    assert wrapped.startswith("/usr/local/bin/lxc-exec")


def test_wrap_command_writes_request_and_tracks_file(tmp_path, monkeypatch):
    coder = DummyCoder(enabled_config(), root=str(tmp_path))

    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mxc.executor.shutil, "which", lambda name: "/usr/local/bin/lxc-exec")

    wrapped = mxc.wrap_command(coder, "echo hi")
    request_file = mxc.take_request_file(coder)

    assert request_file is not None
    assert wrapped == f"/usr/local/bin/lxc-exec {shlex.quote(request_file)}"
    assert mxc.take_request_file(coder) is None

    request = json.loads(open(request_file, encoding="utf-8").read())
    assert request["process"]["commandLine"] == "/bin/sh -c " + shlex.quote("echo hi")
    assert request["filesystem"]["readwritePaths"] == [str(tmp_path)]

    mxc.cleanup_request_file(request_file)


def test_windows_shell_command_line(monkeypatch):
    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Windows")

    assert mxc._shell_command_line("dir") == 'cmd.exe /s /c "dir"'


def test_executor_error_reads_only_mxc_errors():
    envelope = json.dumps({"error": {"code": "malformed_request", "message": "bad version"}})

    assert mxc.executor_error(f"warning\n{envelope}") == "bad version"
    assert mxc.executor_error("Traceback: hook failed") is None
    assert mxc.executor_error('{"error": "from the hook"}') is None
    assert mxc.executor_error("") is None


@pytest.mark.skipif(sys.platform != "win32", reason="needs cmd.exe")
def test_windows_shell_command_line_keeps_quoted_arguments(tmp_path):
    script = tmp_path / "a script.py"
    script.write_text("import sys; print(sys.argv[1])", encoding="utf-8")

    command = mxc._shell_command_line(f'"{sys.executable}" "{script}" "x y"')
    result = subprocess.run(command, capture_output=True, text=True)

    assert result.stdout.strip() == "x y"


def test_posix_quoting_handles_special_characters(monkeypatch):
    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Linux")
    command = "echo 'a b' | grep a > out.txt"

    assert mxc._shell_command_line(command) == "/bin/sh -c " + shlex.quote(command)


def gate_config(tmp_path):
    return {
        "mxc": {
            "enabled": True,
            "request": {
                "version": "1.0.0",
                "filesystem": {
                    "readwritePaths": [f"{tmp_path}/rw"],
                    "readonlyPaths": [f"{tmp_path}/ro"],
                    "deniedPaths": [f"{tmp_path}/rw/secret", f"{tmp_path}/ro/secret"],
                },
            },
        }
    }


def test_read_gate_allows_readonly_and_readwrite(tmp_path):
    coder = DummyCoder(gate_config(tmp_path), root=str(tmp_path))

    mxc.check_read(coder, "ro/file.txt")
    mxc.check_read(coder, "rw/file.txt")


def test_read_gate_denies_denied_and_unlisted_paths(tmp_path):
    coder = DummyCoder(gate_config(tmp_path), root=str(tmp_path))

    with pytest.raises(mxc.MxcError, match="denies access"):
        mxc.check_read(coder, "rw/secret/file.txt")

    with pytest.raises(mxc.MxcError, match="does not allow reading"):
        mxc.check_read(coder, "outside/file.txt")


def test_write_gate_requires_readwrite(tmp_path):
    coder = DummyCoder(gate_config(tmp_path), root=str(tmp_path))

    mxc.check_write(coder, "rw/file.txt")

    with pytest.raises(mxc.MxcError, match="does not allow writing"):
        mxc.check_write(coder, "ro/file.txt")

    with pytest.raises(mxc.MxcError, match="denies access"):
        mxc.check_write(coder, "rw/secret/file.txt")


def test_file_gates_are_noops_when_disabled_or_unconfigured():
    mxc.check_read(DummyCoder(), "anything")
    mxc.check_write(DummyCoder(), "anything")

    no_filesystem = DummyCoder({"mxc": {"enabled": True, "request": {"version": "1.0.0"}}})
    mxc.check_read(no_filesystem, "anything")
    mxc.check_write(no_filesystem, "anything")


def test_file_gates_resolve_relative_paths_against_root(tmp_path):
    coder = DummyCoder(gate_config(tmp_path), root=str(tmp_path))

    mxc.check_read(coder, "ro/../ro/file.txt")

    with pytest.raises(mxc.MxcError, match="does not allow reading"):
        mxc.check_read(coder, "ro/../outside.txt")


def test_parse_mxc_config_accepts_json_string():
    config = mxc.parse_mxc_config(json.dumps(enabled_config()))

    assert config is not None
    assert config.enabled is True


def test_bootstrap_and_version_are_parsed():
    config = mxc.parse_mxc_config(enabled_config(bootstrap=False, version="1.2.0"))

    assert config.bootstrap is False
    assert config.version == "1.2.0"
