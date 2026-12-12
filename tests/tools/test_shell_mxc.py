"""Tool-level tests for Shell command execution through MXC."""

import asyncio
import json
import os
import shlex
from types import SimpleNamespace

import pytest

from cecli.helpers import mxc
from cecli.tools import shell

REQUEST = {
    "version": "1.0.0",
    "containment": "bubblewrap",
    "filesystem": {"readwritePaths": ["{root}"]},
    "network": {"egress": {"default": "deny"}},
}


class FakeIO:
    def __init__(self):
        self.outputs = []
        self.errors = []

    def tool_output(self, message="", type=None, **kwargs):
        self.outputs.append(str(message))

    def tool_error(self, message="", **kwargs):
        self.errors.append(str(message))

    async def stop_input_task(self):
        return None


class FakeCoder:
    def __init__(self, security_config, root, command_timeout=0):
        self.security_config = security_config or {}
        self.root = str(root)
        self.primary_root = str(root)
        self.io = FakeIO()
        self.verbose = False
        self.tui = None
        self.context_management_enabled = False
        self.large_file_token_threshold = 8192
        self.agent_config = {"command_timeout": command_timeout}
        self.args = SimpleNamespace(
            yes_always_commands=True,
            command_prefix=None,
            browser=None,
        )

    def abs_root_path(self, path):
        return os.path.join(self.root, path)

    def local_agent_folder(self, path):
        return f".cecli/agents/test-agent/{path}"

    def format_command_for_execution(self, command, interactive=False):
        return mxc.wrap_command(self, command, interactive=interactive)


@pytest.fixture(autouse=True)
def linux_executor(monkeypatch):
    monkeypatch.setattr(mxc.executor.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mxc.executor.shutil, "which", lambda name: "/usr/local/bin/lxc-exec")


def enabled_config():
    return {"mxc": {"enabled": True, "request": REQUEST}}


def test_execute_runs_command_through_executor(tmp_path, monkeypatch):
    coder = FakeCoder(enabled_config(), root=tmp_path)
    captured = {}

    def fake_run(command, verbose=False, cwd=None, should_print=True):
        executable, request_file = shlex.split(command)
        captured["executable"] = executable
        captured["request_file"] = request_file
        captured["request"] = json.loads(open(request_file, encoding="utf-8").read())

        return 0, "ok"

    monkeypatch.setattr(shell, "run_cmd_subprocess", fake_run)

    response = asyncio.run(shell.Tool.execute(coder, command="echo hi"))

    assert captured["executable"] == "/usr/local/bin/lxc-exec"
    assert captured["request"]["process"]["commandLine"] == ("/bin/sh -c " + shlex.quote("echo hi"))
    assert captured["request"]["process"]["cwd"] == str(tmp_path)
    assert captured["request"]["filesystem"]["readwritePaths"] == [str(tmp_path)]
    assert json.loads(str(response))["errors"] == []
    assert not os.path.exists(captured["request_file"])


def test_execute_reports_missing_executor_without_running(tmp_path, monkeypatch):
    monkeypatch.setattr(mxc.executor.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        mxc.executor,
        "cache_path",
        lambda name=None: str(tmp_path / "missing" / "lxc-exec"),
    )
    coder = FakeCoder(enabled_config(), root=tmp_path)
    called = []

    def fake_run(*args, **kwargs):
        called.append(1)

        return 0, ""

    monkeypatch.setattr(shell, "run_cmd_subprocess", fake_run)

    response = asyncio.run(shell.Tool.execute(coder, command="echo hi"))
    payload = json.loads(str(response))

    assert called == []
    assert payload["result"] == []
    assert "MXC sandbox error" in payload["errors"][0]
    assert "not found on PATH" in payload["errors"][0]
    assert any("MXC sandbox error" in error for error in coder.io.errors)


def test_execute_does_not_touch_call_when_disabled(tmp_path, monkeypatch):
    coder = FakeCoder({}, root=tmp_path)
    captured = {}

    def fake_run(command, verbose=False, cwd=None, should_print=True):
        captured["command"] = command

        return 0, "ok"

    monkeypatch.setattr(shell, "run_cmd_subprocess", fake_run)

    asyncio.run(shell.Tool.execute(coder, command="echo hi"))

    assert captured["command"] == "echo hi"


def test_execute_interactive_command_bypasses_mxc(tmp_path, monkeypatch):
    coder = FakeCoder(enabled_config(), root=tmp_path)
    captured = {}

    def fake_run(command, verbose=False, error_print=None, cwd=None, should_print=True):
        captured["command"] = command

        return 0, "ok"

    monkeypatch.setattr(shell, "run_cmd", fake_run)

    asyncio.run(shell.Tool.execute(coder, command="sudo ls"))

    assert captured["command"] == "sudo ls"
    assert any("bypassed" in output for output in coder.io.outputs)


@pytest.mark.skipif(
    os.environ.get("CECLI_TEST_MXC") != "1" or not os.environ.get("MXC_EXECUTABLE"),
    reason="set CECLI_TEST_MXC=1 and MXC_EXECUTABLE to run against a real MXC executor",
)
def test_integration_foreground_echo(tmp_path):
    request = {
        "version": "1.0.0",
        "filesystem": {
            "readwritePaths": [str(tmp_path)],
            "readonlyPaths": ["/usr", "/lib", "/bin"],
        },
        "network": {"egress": {"default": "deny"}},
    }
    coder = FakeCoder(
        {
            "mxc": {
                "enabled": True,
                "executable": os.environ["MXC_EXECUTABLE"],
                "request": request,
            }
        },
        root=tmp_path,
    )

    response = asyncio.run(shell.Tool.execute(coder, command="echo hello-mxc"))
    payload = json.loads(str(response))

    assert payload["errors"] == []
    assert "hello-mxc" in payload["result"][0]["content"]
