"""Suite-wide isolation. Remote mode is switched on by a file in the owner's
home (~/.fornixdb/remote.json) or by environment variables; a machine set up
that way must not send the test suite's hook runs to its real server. Tests
that exercise remote mode point FORNIXDB_REMOTE_CONFIG at their own file.

The same goes for the owner's machine-level files: the shared tier, the store
registry (which feeds the machine-wide disk cap) and the FornixDB home all
default to ~/.fornixdb. The suite points every one of them at a throwaway
folder, so a test run never writes to, registers in, or prunes against the
real ones — on a dev box or on a server that also runs its own FornixDB."""

import os
import tempfile

for _k in ("FORNIXDB_URL", "FORNIXDB_TOKEN", "FORNIXDB_TOKEN_FILE", "FORNIXDB_REMOTE",
           "FORNIXDB_DB"):
    os.environ.pop(_k, None)
os.environ["FORNIXDB_REMOTE_CONFIG"] = os.path.join(
    tempfile.gettempdir(), f"fornixdb-tests-no-remote-{os.getpid()}", "remote.json")

_home = os.path.join(tempfile.gettempdir(), f"fornixdb-tests-home-{os.getpid()}")
os.environ["FORNIXDB_HOME"] = _home
# never install a real launchd agent / scheduled task / crontab line from a test
os.environ["FORNIXDB_TIMER"] = "off"
os.environ["FORNIXDB_BACKGROUND_SYNC"] = "off"
# the suite may itself run inside an AI agent (CLAUDECODE / AI_AGENT set): its
# commands are a program reading answers, so the large-answer guard treats it
# as a script; tests of the guard set FORNIXDB_CALLER=agent themselves
os.environ["FORNIXDB_CALLER"] = "script"
os.environ["FORNIXDB_SHARED_DB"] = os.path.join(_home, "fornix-shared.db")
os.environ["FORNIXDB_REGISTRY"] = os.path.join(_home, "fornix-stores.json")
# the registry's host adapter reads Claude Code's running-session files: never
# this computer's real ones from a test
os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(_home, "claude-config")

# The suite is often run by a session. What a command does on the owner's
# terminal must not depend on that: tests that need a session id set their own.
os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
