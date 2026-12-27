"""secrets-scan: finds credential-shaped text, never prints it, ignores prose
about passwords, honours secret-ok, and shows up in the dream worklist."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import cli
from fornixdb.consolidate import propose
from fornixdb.core import MemoryStore
from fornixdb.secrets_scan import find, scan

# Built at runtime so this file holds no string a secret scanner would flag.
GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
ANT = "sk-ant-" + "api03-" + "x7Y8z9" * 6
PW = "Tr0ub4dor&3x"


class TestFind(unittest.TestCase):
    def kinds(self, text):
        return [f["kind"] for f in find(text)]

    def test_vendor_shapes(self):
        self.assertEqual(self.kinds(f"push with {GH} now"), ["GitHub token"])
        self.assertEqual(self.kinds(f"key id {AWS}"), ["AWS access key id"])
        self.assertEqual(self.kinds(f"ANTHROPIC_API_KEY={ANT}"), ["Anthropic API key"])
        self.assertEqual(self.kinds("-----BEGIN OPENSSH PRIVATE KEY-----\nabc"),
                         ["private key"])

    def test_password_written_out(self):
        self.assertEqual(self.kinds(f"the router password is {PW}"),
                         ["password or key written out"])
        self.assertEqual(self.kinds(f"pwd: {PW}"), ["password or key written out"])

    def test_login_in_url(self):
        self.assertEqual(self.kinds("db at postgres://app:s3cr3tPass@db.local/x"),
                         ["login in a URL"])

    def test_prose_about_passwords_is_not_a_finding(self):
        for text in ("owner login = password + TOTP with replay block",
                     "the password is incorrect, try again",
                     "password: <your password here>",
                     "token = ${FORNIXDB_TOKEN}",
                     "est. tokens = chars/4 for the footprint",
                     "the password is stored in the Keychain",
                     "[password removed 2026-12-10]"):
            self.assertEqual(find(text), [], text)

    def test_secret_never_appears_in_output(self):
        for secret in (GH, AWS, ANT, PW):
            out = json.dumps(find(f"credential {secret} and password is {secret}"))
            self.assertNotIn(secret, out)

    def test_one_finding_per_span(self):
        self.assertEqual(self.kinds(f"token = {GH}"), ["GitHub token"])


class TestScanStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "fornix.db")
        self.s = MemoryStore(db_path=self.db)
        self.clean = self.s.store("deploy notes", "nothing sensitive here")
        self.leaky = self.s.store("wifi setup", f"the wifi password is {PW}", project="Home")
        self.old = self.s.store("old token", f"used {GH} for pushes")
        self.new = self.s.store("token moved", "the token now lives in the Keychain")
        self.s.supersede(self.old, self.new)

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def test_scan_lists_live_and_superseded(self):
        rows = {r["id"]: r for r in scan(self.s.conn)}
        self.assertEqual(set(rows), {self.leaky, self.old})
        self.assertTrue(rows[self.old]["superseded"])
        self.assertEqual(rows[self.leaky]["project"], "Home")
        ids = {r["id"] for r in scan(self.s.conn, include_superseded=False)}
        self.assertEqual(ids, {self.leaky})

    def test_secret_ok_accepts(self):
        self.s.tag(self.leaky, "secret-ok")
        self.assertNotIn(self.leaky, {r["id"] for r in scan(self.s.conn)})

    def test_dream_worklist_carries_it(self):
        work = propose(self.s)
        self.assertEqual({r["id"] for r in work["secrets"]}, {self.leaky, self.old})

    def test_cli_masks(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["--db", self.db, "--no-shared", "secrets-scan"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn(f"#{self.leaky}", out)
        self.assertNotIn(PW, out)
        self.assertNotIn(GH, out)


if __name__ == "__main__":
    unittest.main()
