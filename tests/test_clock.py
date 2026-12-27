"""One clock setting for a server that stands in another zone than its owner."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ["FORNIXDB_VECTORS"] = "off"

from fornixdb import clock, prospective
from fornixdb import sync as sy
from fornixdb.adapters.mcp_server import FornixMCP
from fornixdb.cli import main as cli_main
from fornixdb.core import now_iso
from fornixdb.timeparse import parse_due, parse_iso, parse_when
from test_sync import SyncCase

try:
    import zoneinfo
    zoneinfo.ZoneInfo("Asia/Tokyo")
    ZONES = True
except Exception:                       # Windows without the tzdata package
    ZONES = False


def set_zone(name):
    return mock.patch.dict(os.environ, {clock.ENV: name})


class ClockTest(unittest.TestCase):
    def test_without_the_setting_it_is_the_computers_own(self):
        with set_zone(""):
            self.assertLess(abs(clock.now() - datetime.now()), timedelta(seconds=5))
            self.assertIsNone(clock.now().tzinfo)
            self.assertEqual(clock.offset_minutes() * 60,
                             datetime.now().astimezone().utcoffset().total_seconds())

    def test_a_name_nobody_knows_is_said_plainly(self):
        with set_zone("Mars/Base"), self.assertRaisesRegex(clock.ClockError, "Mars/Base"):
            clock.now()
        with set_zone(""), mock.patch("sys.stderr"):
            with tempfile.TemporaryDirectory() as d:
                self.assertEqual(cli_main(["--db", os.path.join(d, "t.db"), "serve",
                                           "--timezone", "Mars/Base"]), 2)

    def test_offsets_read_as_people_write_them(self):
        self.assertEqual([clock.offset_text(m) for m in (-360, 0, 330)],
                         ["UTC-06:00", "UTC+00:00", "UTC+05:30"])

    @unittest.skipUnless(ZONES, "this computer has no list of zones")
    def test_a_time_with_its_own_zone_is_converted_to_the_set_one(self):
        with set_zone("Asia/Tokyo"):
            self.assertEqual(parse_iso("2026-12-24T15:00:00Z"), datetime(2026, 12, 25))
            self.assertEqual(parse_due("2036-12-24T09:00:00+09:00"),
                             datetime(2036, 12, 24, 9))

    @unittest.skipUnless(ZONES, "this computer has no list of zones")
    def test_everything_stored_goes_by_the_set_zone(self):
        tokyo = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=9)
        with set_zone("Asia/Tokyo"):
            tools = FornixMCP(":memory:", shared=False)
            st = tools.store
            self.addCleanup(st.close)
            self.assertLess(abs(datetime.fromisoformat(now_iso()) - tokyo),
                            timedelta(seconds=5))
            r = prospective.remind(st, "tea", "in 20 minutes")
            self.assertLess(abs(datetime.fromisoformat(r["due"]) - tokyo
                                - timedelta(minutes=20)), timedelta(seconds=5))
            self.assertEqual(prospective.due(st), [])
            self.assertLess(abs(parse_due("in 1 hour") - tokyo - timedelta(hours=1)),
                            timedelta(seconds=5))
            self.assertLessEqual(parse_when("today")[0], tokyo)
            self.assertIn("(UTC+09:00)", tools.remind_me("tea", "in 1 hour"))

    @unittest.skipUnless(ZONES, "this computer has no list of zones")
    def test_summer_time_counts_at_the_due_time(self):
        with set_zone("America/Chicago"):
            self.assertEqual([clock.offset_text(at=datetime(2026, m, 1)) for m in (1, 7)],
                             ["UTC-06:00", "UTC-05:00"])


class SyncClockTest(SyncCase):
    def test_sync_says_when_the_two_clocks_differ(self):
        st = self.machine("laptop")
        run = lambda: sy.run(st.conn, sy.load(st._db_path))
        self.assertIsNone(run()["clocks"])
        here = clock.offset_minutes()
        real = sy._SyncClient.get

        def get(cli, path, body, **kw):
            d = real(cli, path, body, **kw)
            return {**d, "utc_offset": here + 300} if path == "/sync/info" else d
        with mock.patch.object(sy._SyncClient, "get", get):
            self.assertIn(clock.offset_text(here + 300), run()["clocks"])
        self.assertIn("--timezone", sy.status(st.conn, st._db_path)["clocks"])
        run()
        self.assertIsNone(sy.status(st.conn, st._db_path)["clocks"])


del SyncCase

if __name__ == "__main__":
    unittest.main()
