"""Small repairs from a review: part hours and months in a reminder's time,
and a tool call without an id."""
import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
from datetime import datetime

import pytest

from fornixdb.adapters.mcp_server import FornixMCP
from fornixdb.timeparse import parse_due

NOW = datetime(2026, 12, 31, 10, 0)


@pytest.mark.parametrize("said, due", [
    ("in 1.5 hours", datetime(2026, 12, 31, 11, 30)),
    ("in 2.5 days", datetime(2027, 1, 2, 22, 0)),
    ("in a month", datetime(2027, 1, 31, 10, 0)),
    ("in 2 months", datetime(2027, 2, 28, 10, 0)),     # a shorter month: its last day
    ("in 14 months", datetime(2028, 2, 29, 10, 0)),
    ("in 12 months", datetime(2027, 12, 31, 10, 0)),
])
def test_part_hours_and_months(said, due):
    assert parse_due(said, now=NOW) == due


@pytest.mark.parametrize("said", ["in 1.5 months", "tomorrow at 9", "in 999999 weeks"])
def test_still_refused(said):
    with pytest.raises(ValueError):
        parse_due(said, now=NOW)


def test_a_tool_call_without_an_id_runs_nothing(tmp_path):
    s = FornixMCP(str(tmp_path / "s.db"))
    call = {"jsonrpc": "2.0", "method": "tools/call",
            "params": {"name": "remember", "arguments": {"title": "Fence", "content": "Paint the fence"}}}
    assert s.handle(call) is None
    n = lambda: s.store.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
    assert n() == 0
    assert s.handle({**call, "id": 0})["result"]["isError"] is False    # 0 is an id
    assert n() == 1
