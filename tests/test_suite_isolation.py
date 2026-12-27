"""Every test file keeps to throwaway folders, whichever program runs it."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fornixdb.db import _register_store

HERE = Path(__file__).parent


class TestSuiteIsolation(unittest.TestCase):
    def test_every_file_loads_the_isolation_first(self):
        for p in sorted(HERE.glob("test_*.py")):
            first = next(n for n in ast.parse(p.read_text(encoding="utf-8")).body
                         if isinstance(n, (ast.Import, ast.ImportFrom))
                         and getattr(n, "module", "") != "__future__")
            self.assertTrue(isinstance(first, ast.Import)
                            and first.names[0].name == "conftest", p.name)

    def test_plain_unittest_gets_a_throwaway_home(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("FORNIXDB_")}
        out = subprocess.run(
            [sys.executable, "-c", "import test_decay, os; print(os.environ['FORNIXDB_SHARED_DB'])"],
            cwd=HERE, env={**env, "PYTHONPATH": str(HERE.parent)},
            capture_output=True, text=True, timeout=60)
        self.assertIn("fornixdb-tests-home-", out.stdout, out.stderr)

    @unittest.skipUnless(os.name == "posix", "/tmp is a POSIX folder")
    def test_a_store_under_tmp_is_not_listed(self):
        with tempfile.TemporaryDirectory() as d:
            reg = Path(d) / "stores.json"
            with mock.patch.dict(os.environ, {"FORNIXDB_REGISTRY": str(reg)}), \
                    mock.patch.object(tempfile, "gettempdir", lambda: d):
                _register_store(Path("/tmp/scratch/m.db"))
                self.assertFalse(reg.exists())
                _register_store(Path("/tmpfoo/m.db"))       # only looks like it
            self.assertEqual(json.loads(reg.read_text()), [str(Path("/tmpfoo/m.db").resolve())])


if __name__ == "__main__":
    unittest.main()
