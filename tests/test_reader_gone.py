"""`fornixdb ... | head -1`: the reader closing the pipe is no failure."""
import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fornixdb.core import MemoryStore

ROOT = str(Path(__file__).parents[1])


def run_unread(tmp_path, *args, both=True):
    """Run a command whose output nobody reads: the pipe is closed at once."""
    r, w = os.pipe()
    os.close(r)
    env = {**os.environ, "PYTHONPATH": ROOT, "FORNIXDB_VECTORS": "off",
           "FORNIXDB_SHARED_DB": str(tmp_path / "shared.db")}
    try:
        return subprocess.run([sys.executable, "-m", "fornixdb", "--db",
                               str(tmp_path / "s.db"), *args], stdout=w,
                              stderr=w if both else subprocess.PIPE, env=env, timeout=60)
    finally:
        os.close(w)


@pytest.mark.parametrize("both", [True, False])
def test_a_save_nobody_reads_is_a_save(tmp_path, both):
    p = run_unread(tmp_path, "--create", "store", "--gist", "Paint the fence", both=both)
    assert p.returncode == 0
    assert both or b"BrokenPipe" not in p.stderr
    s = MemoryStore(str(tmp_path / "s.db"))
    assert [r[0] for r in s.conn.execute("SELECT gist FROM memory")] == ["Paint the fence"]
    s.close()
    assert not (tmp_path / "error_log.jsonl").exists()


def test_a_read_nobody_reads(tmp_path):
    MemoryStore(str(tmp_path / "s.db")).store("Paint the fence")
    p = run_unread(tmp_path, "recall", "fence", both=False)
    assert (p.returncode, b"BrokenPipe" in p.stderr) == (0, False)
    assert not (tmp_path / "error_log.jsonl").exists()


def test_a_real_failure_is_still_one(tmp_path):
    p = run_unread(tmp_path, "--create", "store", "--gist", "x", "--event-time", "nonsense")
    assert p.returncode == 2
