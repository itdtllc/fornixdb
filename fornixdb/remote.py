"""Remote mode: this machine's memory lives on a FornixDB server.

Once a machine's store has been pushed (`fornixdb push`), its Claude Code hooks
should read and write the server, not the old file. Point them there once:

    fornixdb remote set --to https://memory.example.com --token-file ~/token

That writes ~/.fornixdb/remote.json (owner-only). The hook commands in the
host's settings stay exactly as they are; each hook checks for this file and,
when it is there, sends the store-side half of its work to the server:

  * prompt recall  → POST /hook/recall   (the server runs the same recall)
  * tool pulse     → POST /hook/pulse
  * session end    → POST /hook/session  (the transcript is read and summarized
                     HERE — it never leaves this machine whole; only the
                     summary the local capture would have stored is sent)

The server stamps everything with the token's client name, so the store knows
which machine wrote what. FORNIXDB_URL + FORNIXDB_TOKEN (or
FORNIXDB_TOKEN_FILE) override the file; FORNIXDB_REMOTE=off forces local mode.

Offline: recall and pulses are best-effort and simply add nothing. A session
capture that can't reach the server is kept in ~/.fornixdb/outbox.jsonl and
sent at the next session end that can (or by `fornixdb remote flush`), so the
laptop on a plane still remembers.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path

from .push import base_url, check_transport, open_url

OUTBOX_MAX = 5000          # captures kept while offline; oldest dropped beyond


class RemoteError(RuntimeError):
    pass


def _home() -> Path:
    return Path(os.environ.get("FORNIXDB_HOME", "") or "~/.fornixdb").expanduser()


def config_path() -> Path:
    return Path(os.environ.get("FORNIXDB_REMOTE_CONFIG", "")
                or _home() / "remote.json").expanduser()


def outbox_path() -> Path:
    return config_path().with_name("outbox.jsonl")


def _owner_only_write(path: Path, text: str) -> None:
    from .db import _restrict_to_owner_path
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    _restrict_to_owner_path(path)


def passing_refusal(why: str) -> bool:
    """A no that is about the login or the store, not about the change: a missing
    scope, the wrong kind of token, a frozen store. The owner can put that right,
    and then the same change is taken, so one that waits must go on waiting."""
    return re.search(r"needs memory\.write|insufficient_scope|assistant's token|"
                     r"store is frozen", why or "") is not None


class RemoteClient:
    def __init__(self, url: str, token: str, *, ca_file: str | None = None,
                 insecure_lan: bool = False):
        self.url = base_url(url)
        check_transport(self.url, insecure_lan=insecure_lan)
        self.token = token
        self.ca_file = ca_file
        self.ctx = ssl.create_default_context(cafile=ca_file) if ca_file else None

    def hook(self, path: str, body: dict, *, timeout: float = 8) -> dict:
        """One POST, no retries: hooks sit in the user's way and must not
        stall. Raises RemoteError on any failure."""
        req = urllib.request.Request(
            self.url + path, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with open_url(req, timeout=timeout, context=self.ctx) as r:
                d = json.loads(r.read() or b"{}")
                return d if isinstance(d, dict) else {}
        except urllib.error.HTTPError as e:
            try:
                why = json.loads(e.read() or b"{}").get("error", "")
            except ValueError:
                why = ""
            raise RemoteError(f"server said {e.code} {why}".rstrip()) from e
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
            raise RemoteError(f"server unreachable: {getattr(e, 'reason', e)}") from e

    # ---- session capture, with the offline outbox
    def capture(self, transcript: str, session_id: str | None) -> str:
        from .adapters.claude_code_session_end import prepare_capture
        cap = prepare_capture(transcript, session_id)
        if isinstance(cap, str):
            return cap
        try:
            out = self.hook("/hook/session", cap, timeout=15)
        except RemoteError as e:
            spool(cap)
            return f"{e} — kept in the outbox, sent at the next session end"
        sent, left = self.flush()
        tail = f"; outbox: {sent} sent" + (f", {left} still waiting" if left else "") \
            if (sent or left) else ""
        return f"{out.get('status', 'sent')} on {self.url}{tail}"

    def flush(self) -> tuple[int, int]:
        """Send what the outbox holds. Returns (sent, still waiting)."""
        box = outbox_path()
        if not box.exists():
            return 0, 0
        lines = _outbox_lines(box)
        done = []
        for ln in lines:
            try:
                cap = json.loads(ln)
            except ValueError:
                continue                      # a torn line: nothing to save
            try:
                self.hook("/hook/session", cap, timeout=15)
                done.append(ln)
            except RemoteError:
                break                         # stop at the first failure, keep order
        # Sending can take a while, and another session may have added its
        # capture meanwhile: read again, and take out only what was sent.
        with _outbox_lock(box):
            keep = _outbox_lines(box)
            for ln in done:
                if ln in keep:
                    keep.remove(ln)
            keep = [ln for ln in keep if _whole(ln)]
            if keep:
                _owner_only_write(box, "\n".join(keep) + "\n")
            else:
                box.unlink(missing_ok=True)
        return len(done), len(keep)


def _whole(line: str) -> bool:
    try:
        json.loads(line)
        return True
    except ValueError:
        return False


def _outbox_lines(box: Path) -> list[str]:
    try:
        # not splitlines(): it also breaks at characters a capture may hold
        return [ln for ln in box.read_text(encoding="utf-8").split("\n") if ln.strip()]
    except FileNotFoundError:
        return []


@contextlib.contextmanager
def _outbox_lock(box: Path, wait: float = 5.0, stale: float = 30.0):
    """One session at a time reads and rewrites the outbox (never held while
    sending). A lock nobody lets go of is passed over after `wait`: a capture
    kept without it beats one not kept."""
    lock, mine, end = box.with_name(box.name + ".lock"), False, time.monotonic() + wait
    box.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    while not mine:
        try:
            os.close(os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            mine = True
        except OSError:                       # held (Windows: or just being deleted)
            try:
                if time.time() - lock.stat().st_mtime > stale:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= end:
                break
            time.sleep(0.02)
    try:
        yield
    finally:
        if mine:
            try:
                lock.unlink(missing_ok=True)
            except OSError:
                pass


def spool(cap: dict) -> None:
    box = outbox_path()
    with _outbox_lock(box):
        lines = [*_outbox_lines(box), json.dumps(cap, ensure_ascii=False)]
        _owner_only_write(box, "\n".join(lines[-OUTBOX_MAX:]) + "\n")


def outbox_count() -> int:
    return len(_outbox_lines(outbox_path()))


def load_config() -> dict | None:
    """The saved remote config, or None. Environment variables win."""
    if os.environ.get("FORNIXDB_REMOTE", "").lower() in ("off", "0", "false", "local"):
        return None
    url = os.environ.get("FORNIXDB_URL", "").strip()
    if url:
        tok = os.environ.get("FORNIXDB_TOKEN", "").strip()
        tf = os.environ.get("FORNIXDB_TOKEN_FILE", "").strip()
        if not tok and tf:
            tok = Path(tf).expanduser().read_text().strip()
        return {"url": url, "token": tok, "source": "environment"}
    p = config_path()
    if not p.exists():
        return None
    d = json.loads(p.read_text(encoding="utf-8"))
    d["source"] = str(p)
    return d


def remote_config() -> RemoteClient | None:
    """The client hooks should use, or None for local mode."""
    d = load_config()
    if not d:
        return None
    if not d.get("token"):
        raise RemoteError(f"remote mode is on ({d['source']}) but no token is set")
    return RemoteClient(d["url"], d["token"], ca_file=d.get("ca_file"),
                        insecure_lan=bool(d.get("insecure_lan")))


def save_config(url: str, token: str, *, ca_file: str | None = None,
                insecure_lan: bool = False) -> Path:
    url = base_url(url)
    check_transport(url, insecure_lan=insecure_lan)
    d = {"url": url, "token": token}
    if ca_file:
        d["ca_file"] = str(Path(ca_file).expanduser().resolve())
    if insecure_lan:
        d["insecure_lan"] = True
    p = config_path()
    _owner_only_write(p, json.dumps(d, indent=2) + "\n")
    return p


def clear_config() -> bool:
    p = config_path()
    if p.exists():
        p.unlink()
        return True
    return False
