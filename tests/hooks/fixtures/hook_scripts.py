"""Fixture hook script implementing the Anthropic output contract by mode.

Usage: python hook_scripts.py <mode>

Modes:
  ok            exit 0, no stdout
  exit2         stderr reason + exit 2 (blocking)
  deny          stdout permissionDecision=deny + reason, exit 0
  blockstop     stdout decision=block + reason, exit 0 (Stop event)
  postblock     stdout decision=block + reason, exit 0 (PostToolUse feedback)
  context       stdout additionalContext, exit 0
  plaintext     plain-text stdout, exit 0
  continuefalse stdout {"continue": false}, exit 0
  slow          sleep 5s (used with a 1s hook timeout)
"""

import json
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"

if mode == "exit2":
    sys.stderr.write("blocked by policy")
    sys.exit(2)
if mode == "deny":
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "permissionDecision": "deny",
                    "reason": "no edits allowed",
                }
            }
        )
    )
elif mode == "blockstop":
    print(json.dumps({"decision": "block", "reason": "stop reason from hook"}))
elif mode == "postblock":
    print(json.dumps({"decision": "block", "reason": "post tool feedback"}))
elif mode == "context":
    print(json.dumps({"additionalContext": "injected context text"}))
elif mode == "plaintext":
    print("plain context text")
elif mode == "continuefalse":
    print(json.dumps({"continue": False}))
elif mode == "slow":
    time.sleep(5)
sys.exit(0)
