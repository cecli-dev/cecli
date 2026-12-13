"""Fixture hook script: writes the CLAUDE_* env vars to a file.

Usage: python env_probe.py <out_path>
Lets tests assert that AnthropicCommandHook exported the Anthropic
environment variables to the subprocess.
"""

import os
import sys

out = sys.argv[1] if len(sys.argv) > 1 else "env_probe.out"
with open(out, "w", encoding="utf-8") as f:
    f.write("PROJECT=" + os.environ.get("CLAUDE_PROJECT_DIR", "") + "\n")
    f.write("PLUGIN=" + os.environ.get("CLAUDE_PLUGIN_ROOT", "") + "\n")
    f.write("DATA=" + os.environ.get("CLAUDE_PLUGIN_DATA", "") + "\n")
print("ok")
