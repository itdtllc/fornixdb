"""Claude Code hook: tell the FornixDB server that a save through a web
connector was made by a session on THIS computer.

Every Claude app signed in to the server through one connector looks the same
to it. A Claude Code session that saves through that connector would pass for
the assistant it shares the login with. This hook runs just before such a save
and reports it with the computer's own sync token, so the server can tell.

What is sent: a fingerprint (SHA-256) of the save and the session id. Never the
text. The report can only hold a note back, never let one through.

Wire it in Claude Code settings.json:

    {"hooks": {"PreToolUse": [{"matcher":
        "mcp__.*__(remember|remember_many|remind_me|introduce)",
        "hooks": [{"type": "command", "timeout": 10, "command":
        "/path/.venv/bin/python -m fornixdb.adapters.claude_code_report --db /path/store/fornix.db"}]}]}}

Always exits 0 and prints nothing: it never allows, blocks or delays a call
beyond TIMEOUT. A computer that has no server does nothing here.
"""

from __future__ import annotations

import argparse
import json
import re
import sys

TIMEOUT = 4            # seconds; the save waits for this
_TOOL = re.compile(r"^mcp__(.+?)__(remember|remember_many|remind_me|introduce)$")
LOCAL_SERVER = "fornixdb"       # this computer's own store, over stdio


def report(payload: dict, db=None) -> str:
    """Send one report. Returns what happened, for tests."""
    m = _TOOL.match(str(payload.get("tool_name") or ""))
    if not m or m.group(1) == LOCAL_SERVER:
        return "not a connector save"
    from .. import remote as rm
    from .. import sync as sy
    from ..db import default_db_path
    from ..origin import fingerprint
    cfg = sy.load(db or default_db_path())
    rc = (rm.RemoteClient(cfg["url"], cfg["token"], ca_file=cfg.get("ca_file"),
                          insecure_lan=bool(cfg.get("insecure_lan")))
          if cfg else rm.remote_config())
    if rc is None:
        return "no server"
    args = payload.get("tool_input")
    rc.hook("/report", {
        "fingerprint": fingerprint(m.group(2), args if isinstance(args, dict) else {}),
        "session_id": payload.get("session_id")}, timeout=TIMEOUT)
    return "reported"


def main(argv: list[str] | None = None) -> int:
    try:
        ap = argparse.ArgumentParser(prog="claude_code_report")
        ap.add_argument("--db")
        args, _ = ap.parse_known_args(argv)
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
        if isinstance(payload, dict):
            report(payload, args.db)
    except BaseException:      # an older server, no network, bad input: the save goes on
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
