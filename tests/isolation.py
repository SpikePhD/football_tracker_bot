"""
Keep test runs away from the live bot's files.

Every test module imports this first. It points BOT_MEMORY_DIR (memory, state and
logs) at a throwaway folder before any bot module is imported, and removes the
folder when the test run ends. test_isolation.py checks that it worked.
"""

import atexit
import os
import shutil
import tempfile

if not os.environ.get("BOT_MEMORY_DIR"):
    _memory_dir = tempfile.mkdtemp(prefix="bot_memory_tests_")
    os.environ["BOT_MEMORY_DIR"] = _memory_dir
    atexit.register(shutil.rmtree, _memory_dir, ignore_errors=True)
os.environ["BOT_IGNORE_LOCAL_CONFIG"] = "1"
