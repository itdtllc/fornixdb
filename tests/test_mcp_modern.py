"""The stdio server speaks MCP revision 2026-07-28 (no handshake: every
request names its version in `_meta`) beside the older `initialize` way."""
import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from fornixdb.adapters.mcp_server import FornixMCP, MODERN_VERSION

P = "io.modelcontextprotocol/"
META = {P + "protocolVersion": MODERN_VERSION,
        P + "clientInfo": {"name": "t", "version": "1"},
        P + "clientCapabilities": {}}


def req(i, method, meta=META, **params):
    if meta is not None:
        params["_meta"] = meta
    return {"jsonrpc": "2.0", "id": i, "method": method, "params": params}


@pytest.fixture
def srv(tmp_path):
    s = FornixMCP(db_path=tmp_path / "m.db", shared=False)
    yield s
    s.store.close()


def test_discover_says_what_the_server_speaks(srv):
    r = srv.handle(req("d", "server/discover"), modern=True)["result"]
    assert r["resultType"] == "complete"
    assert r["supportedVersions"] == [MODERN_VERSION]
    assert r["capabilities"] == {"tools": {}}
    assert r["_meta"][P + "serverInfo"]["name"] == "fornixdb"
    assert "recall_timeline" in r["instructions"]
    assert isinstance(r["ttlMs"], int) and r["cacheScope"] in ("public", "private")


def test_list_and_call_without_a_handshake(srv):
    r = srv.handle(req(1, "tools/list"), modern=True)["result"]
    assert r["resultType"] == "complete" and r["tools"]
    assert "ttlMs" in r and "cacheScope" in r
    r = srv.handle(req(2, "tools/call", name="remember",
                       arguments={"title": "m", "content": "modern way"}),
                   modern=True)["result"]
    assert r["resultType"] == "complete" and r["isError"] is False
    assert P + "serverInfo" in r["_meta"]
    r = srv.handle(req(3, "tools/call", name="no_such_tool", arguments={}), modern=True)
    assert r["error"]["code"] == -32602


def test_a_version_it_does_not_speak_is_named_with_those_it_does(srv):
    meta = {**META, P + "protocolVersion": "1900-01-01"}
    e = srv.handle(req(1, "tools/list", meta=meta), modern=True)["error"]
    assert e["code"] == -32022
    assert e["data"]["requested"] == "1900-01-01"
    assert MODERN_VERSION in e["data"]["supported"]
    assert "2025-11-25" in e["data"]["supported"]


def test_a_request_missing_a_needed_field_is_refused(srv):
    meta = {P + "protocolVersion": MODERN_VERSION}
    assert srv.handle(req(1, "tools/list", meta=meta), modern=True)["error"]["code"] == -32602
    assert srv.handle(req(2, "server/discover", meta=None),
                      modern=True)["error"]["code"] == -32602
    assert srv.handle(req(3, "ping"), modern=True)["error"]["code"] == -32601


def test_a_cancel_notice_gets_no_answer(srv):
    note = {"jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": 1, "_meta": META}}
    assert srv.handle(note, modern=True) is None


def test_the_handshake_still_works_beside_it(srv):
    r = srv.handle(req(1, "initialize", meta=None, protocolVersion="2025-06-18"),
                   modern=True)["result"]
    assert r["protocolVersion"] == "2025-06-18"
    r = srv.handle(req(2, "tools/list", meta=None), modern=True)["result"]
    assert "resultType" not in r and r["tools"]
    # a revision without a handshake asked for by handshake: the newest with one
    r = srv.handle(req(3, "initialize", meta=None, protocolVersion=MODERN_VERSION),
                   modern=True)["result"]
    assert r["protocolVersion"] == "2025-11-25"
    r = srv.handle({"jsonrpc": "2.0", "id": 4, "method": "initialize"}, modern=True)["result"]
    assert r["protocolVersion"] == "2024-11-05"


def test_other_callers_of_handle_are_answered_as_before(srv):
    r = srv.handle(req(1, "tools/list"))["result"]
    assert "resultType" not in r
    assert srv.handle(req(2, "server/discover"))["error"]["code"] == -32601


def test_over_the_wire_without_a_handshake(tmp_path):
    lines = "\n".join(json.dumps(m) for m in [
        req("d", "server/discover"),
        req(2, "tools/call", name="remember",
            arguments={"title": "wire", "content": "no handshake"}),
        req(3, "tools/call", name="recall_memory", arguments={"query": "no handshake"}),
    ]) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "fornixdb.adapters.mcp_server",
         "--db", str(tmp_path / "rt.db"), "--no-shared"],
        input=lines, capture_output=True, text=True, timeout=60,
        encoding="utf-8", env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])})
    resps = {r["id"]: r for r in map(json.loads, proc.stdout.strip().splitlines())}
    assert resps["d"]["result"]["supportedVersions"] == [MODERN_VERSION]
    assert "stored #1" in resps[2]["result"]["content"][0]["text"]
    assert resps[3]["result"]["resultType"] == "complete"
    assert "no handshake" in resps[3]["result"]["content"][0]["text"]


def test_an_odd_line_does_not_end_the_server(tmp_path):
    lines = "\n".join([
        "[]", '"s"', "5", "null",
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [1]}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": [1]}}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "recall_memory", "arguments": "abc"}}),
        json.dumps(req(4, "tools/call", name=[1])),
        json.dumps(req("d", "server/discover")),
    ]) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "fornixdb.adapters.mcp_server",
         "--db", str(tmp_path / "rt.db"), "--no-shared"],
        input=lines, capture_output=True, text=True, timeout=60,
        encoding="utf-8", env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])})
    resps = {r["id"]: r for r in map(json.loads, proc.stdout.strip().splitlines())}
    assert proc.returncode == 0
    assert set(resps) == {1, 2, 3, 4, "d"}
    assert all("error" in resps[i] for i in (1, 2, 3, 4))
    assert resps["d"]["result"]["supportedVersions"] == [MODERN_VERSION]


def test_a_version_with_a_handshake_asked_the_new_way(srv):
    meta = {**META, P + "protocolVersion": "2025-06-18"}
    e = srv.handle(req(1, "tools/list", meta=meta), modern=True)["error"]
    assert e["code"] == -32022 and e["data"]["supported"] == [MODERN_VERSION]
