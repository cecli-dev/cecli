"""Fixture hook script: reads the JSON envelope from stdin and records it.

The envelope is written to the path in the ECHO_OUT env var so tests can
assert on exactly what AnthropicCommandHook piped to the subprocess.
"""

import json
import os
import sys

data = json.load(sys.stdin)
out = os.environ.get("ECHO_OUT")
if out:
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f)
print("ok")
