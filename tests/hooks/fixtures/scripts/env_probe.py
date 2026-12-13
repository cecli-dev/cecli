"""Write the CLAUDE_* environment variables seen by the hook to ``$ECHO_OUT``.

NOT a pytest test file (no ``test_`` prefix). Used by the Anthropic hook
execution tests to assert that placeholder variables are exported to the
hook process, not only substituted into the command string.
"""

import json
import os
import sys


def main():
    """Persist the three placeholder environment variables as JSON."""
    path = os.environ.get("ECHO_OUT")
    if not path:
        print("ECHO_OUT is not set", file=sys.stderr)
        return 1
    payload = {
        "CLAUDE_PROJECT_DIR": os.environ.get("CLAUDE_PROJECT_DIR", ""),
        "CLAUDE_PLUGIN_ROOT": os.environ.get("CLAUDE_PLUGIN_ROOT", ""),
        "CLAUDE_PLUGIN_DATA": os.environ.get("CLAUDE_PLUGIN_DATA", ""),
    }
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
