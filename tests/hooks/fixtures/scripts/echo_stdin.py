"""Write the stdin envelope received by the hook to ``$ECHO_OUT``.

NOT a pytest test file (no ``test_`` prefix). Used by the Anthropic hook
execution tests to assert the exact JSON envelope cecli sends on stdin.
"""

import os
import sys


def main():
    """Persist the raw stdin payload so the test can inspect it."""
    path = os.environ.get("ECHO_OUT")
    if not path:
        print("ECHO_OUT is not set", file=sys.stderr)
        return 1
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(sys.stdin.read())
    return 0


if __name__ == "__main__":
    sys.exit(main())
