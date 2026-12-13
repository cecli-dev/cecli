"""Subprocess harness for Anthropic hook tests.

NOT a pytest test file (no ``test_`` prefix). Invoked by
``tests/hooks/test_anthropic.py`` as the hook command so the real
Anthropic output contract (stdin envelope, exit codes, stdout JSON) is
exercised end to end.

Modes:
    ok             exit 0, no output
    echo           write received stdin envelope to $ECHO_OUT
    exit2          exit 2, blocking reason on stderr
    deny           stdout permissionDecision=deny (PreToolUse)
    allow          stdout permissionDecision=allow (PreToolUse)
    blockstop      stdout decision=block (Stop)
    postblock      stdout decision=block (PostToolUse)
    context        stdout additionalContext
    plaintext      plain (non-JSON) stdout
    continuefalse  stdout continue=false
    envprobe       write CLAUDE_* env vars to $ECHO_OUT
    slow           sleep $HOOK_SLEEP_SECONDS (timeout tests)
"""

import json
import os
import sys
import time


def _write_out(text):
    path = os.environ.get("ECHO_OUT")
    if not path:
        return
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _emit(payload):
    """Print a JSON payload on stdout (Anthropic decision contract)."""
    print(json.dumps(payload))


def main():
    """Run one hook mode and return the process exit code."""
    mode = sys.argv[1] if len(sys.argv) > 1 else "ok"

    if mode == "ok":
        return 0

    if mode == "echo":
        # Write the received stdin envelope verbatim so the test can assert the
        # exact fields the hook script was given.
        _write_out(sys.stdin.read())
        return 0

    if mode == "exit2":
        # Anthropic exit code 2 = blocking error; stderr becomes the reason.
        print("blocked by hook policy", file=sys.stderr)
        return 2

    if mode == "deny":
        _emit(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "destructive tool denied by hook",
                }
            }
        )
        return 0

    if mode == "allow":
        _emit(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                }
            }
        )
        return 0

    if mode == "blockstop":
        # Stop hook: decision=block keeps the agent running with the reason.
        _emit({"decision": "block", "reason": "finish the remaining TODO first"})
        return 0

    if mode == "postblock":
        # PostToolUse: decision=block surfaces the reason as model feedback.
        _emit({"decision": "block", "reason": "review the tool output before continuing"})
        return 0

    if mode == "context":
        _emit(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": "injected by hook: run pytest",
                }
            }
        )
        return 0

    if mode == "plaintext":
        # Non-JSON stdout on exit 0 is injected as context (START/ON_MESSAGE).
        print("plain context line from hook")
        return 0

    if mode == "continuefalse":
        _emit({"continue": False, "stopReason": "halted by hook"})
        return 0

    if mode == "envprobe":
        _write_out(
            json.dumps(
                {
                    "CLAUDE_PROJECT_DIR": os.environ.get("CLAUDE_PROJECT_DIR", ""),
                    "CLAUDE_PLUGIN_ROOT": os.environ.get("CLAUDE_PLUGIN_ROOT", ""),
                    "CLAUDE_PLUGIN_DATA": os.environ.get("CLAUDE_PLUGIN_DATA", ""),
                }
            )
        )
        return 0

    if mode == "slow":
        seconds = float(os.environ.get("HOOK_SLEEP_SECONDS", "5"))
        time.sleep(seconds)
        return 0

    print(f"unknown mode: {mode}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
