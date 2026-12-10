import tests.isolation  # noqa: F401  (must stay the first import)

import os
import pathlib
import unittest

import config
from modules import match_state, storage

LIVE_MEMORY = pathlib.Path(__file__).resolve().parent.parent / "bot_memory"


class TestIsolationTests(unittest.TestCase):
    """Tests must never read or write the live bot's memory, state or logs."""

    def test_memory_and_logs_point_outside_the_live_folder(self):
        for path in (storage.BOT_MEMORY_DIR, match_state.BOT_MEMORY_DIR, pathlib.Path(config.LOG_FILE_PATH)):
            self.assertNotEqual(LIVE_MEMORY, path.resolve())
            self.assertNotIn(LIVE_MEMORY, path.resolve().parents)

    def test_every_test_module_imports_isolation_first(self):
        tests_dir = pathlib.Path(__file__).resolve().parent
        for path in sorted(tests_dir.glob("test_*.py")):
            first_import = next(
                line for line in path.read_text(encoding="utf-8").splitlines()
                if line.startswith(("import ", "from "))
            )
            with self.subTest(path.name):
                self.assertEqual(first_import.split("#")[0].strip(), "import tests.isolation")


if __name__ == "__main__":
    unittest.main()
