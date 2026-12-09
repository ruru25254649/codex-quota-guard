"""Hook entry point: imports the guard as a module so Python caches its bytecode (a script run
directly is compiled on every start, and hooks start often)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from codex_quota import hook_main  # noqa: E402

sys.exit(hook_main(sys.argv[1] if len(sys.argv) > 1 else ""))
