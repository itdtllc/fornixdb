import unittest
from datetime import datetime, timedelta

from fornixdb.timeparse import parse_when

NOW = datetime(2026, 6, 10, 15, 30)  # a Wednesday


class TestParseWhen(unittest.TestCase):
    def r(self, text):
        return parse_when(text, now=NOW)

    def test_today_yesterday(self):
        s, e = self.r("today")
        self.assertEqual(s, datetime(2026, 6, 10))
        self.assertEqual(e, datetime(2026, 6, 11))
        s, _ = self.r("yesterday")
        self.assertEqual(s, datetime(2026, 6, 9))

    def test_parts_of_days(self):
        s, e = self.r("last night")  # includes the small hours of today
        self.assertEqual(s, datetime(2026, 6, 9, 17))
        self.assertEqual(e, datetime(2026, 6, 10, 6))
        s, e = self.r("this morning")
        self.assertEqual(s, datetime(2026, 6, 10))
        self.assertEqual(e, datetime(2026, 6, 10, 12))
        s, e = self.r("tonight")
        self.assertEqual(s, datetime(2026, 6, 10, 17))
        self.assertEqual(e, datetime(2026, 6, 11, 6))
        s, e = self.r("yesterday morning")
        self.assertEqual(s, datetime(2026, 6, 9))
        self.assertEqual(e, datetime(2026, 6, 9, 12))

    def test_earlier_today_runs_start_of_day_to_now(self):
        for phrase in ("earlier today", "earlier in the day", "today so far",
                       "so far today"):
            s, e = self.r(phrase)
            self.assertEqual(s, datetime(2026, 6, 10), phrase)         # start of today
            self.assertEqual(e, NOW + timedelta(seconds=1), phrase)

    def test_past_hour_and_relative_units(self):
        for phrase in ("past hour", "last hour", "the past hour", "just now"):
            s, e = self.r(phrase)
            self.assertEqual(s, NOW - timedelta(hours=1), phrase)
            self.assertEqual(e, NOW + timedelta(seconds=1), phrase)
        s, e = self.r("past 2 hours")
        self.assertEqual(s, NOW - timedelta(hours=2))
        s, e = self.r("last 30 minutes")
        self.assertEqual(s, NOW - timedelta(minutes=30))

    def test_colloquial_last_minute_is_just_now(self):
        # "what just happened in the last minute" means the immediate past,
        # not a literal 60 seconds — same window as "just now"
        for phrase in ("the last minute", "last minute", "in the last minute",
                       "the past minute", "within the last minute",
                       "the last few minutes", "past few minutes",
                       "the last couple of minutes", "in the past few moments"):
            s, e = self.r(phrase)
            self.assertEqual(s, NOW - timedelta(hours=1), phrase)
            self.assertEqual(e, NOW + timedelta(seconds=1), phrase)

    def test_future_windows_for_prospective_queries(self):
        # "what's coming up tomorrow?" over reminder rows (event_time = due)
        s, e = self.r("tomorrow")                       # NOW is Wed 2026-06-10
        self.assertEqual(s, datetime(2026, 6, 11))
        self.assertEqual(e, datetime(2026, 6, 12))
        s, e = self.r("tomorrow morning")
        self.assertEqual((s, e), (datetime(2026, 6, 11), datetime(2026, 6, 11, 12)))
        s, e = self.r("tomorrow evening")
        self.assertEqual((s, e), (datetime(2026, 6, 11, 17), datetime(2026, 6, 12, 6)))
        s, e = self.r("next week")
        self.assertEqual((s, e), (datetime(2026, 6, 15), datetime(2026, 6, 22)))
        s, e = self.r("next month")
        self.assertEqual((s, e), (datetime(2026, 7, 1), datetime(2026, 8, 1)))
        for phrase in ("upcoming", "coming up", "soon"):
            s, e = self.r(phrase)
            self.assertEqual((s, e), (NOW, NOW + timedelta(days=7)), phrase)

    def test_units_ago_is_a_single_window(self):
        s, e = self.r("2 hours ago")
        self.assertEqual(s, NOW - timedelta(hours=2))
        self.assertEqual(e, NOW - timedelta(hours=1))
        s, e = self.r("30 minutes ago")
        self.assertEqual(s, NOW - timedelta(minutes=30))
        self.assertEqual(e, NOW - timedelta(minutes=29))
        s, e = self.r("an hour ago")
        self.assertEqual(s, NOW - timedelta(hours=1))

    def test_last_thursday(self):
        s, e = self.r("last thursday")
        self.assertEqual(s, datetime(2026, 6, 4))  # Thu before Wed 6/10
        self.assertEqual(e, datetime(2026, 6, 5))

    def test_bare_weekday_is_most_recent(self):
        s, _ = self.r("wednesday")  # today is Wednesday
        self.assertEqual(s, datetime(2026, 6, 10))

    def test_last_weekday_today_means_prior_week(self):
        s, _ = self.r("last wednesday")
        self.assertEqual(s, datetime(2026, 6, 3))

    def test_weeks(self):
        s, e = self.r("this week")
        self.assertEqual(s, datetime(2026, 6, 8))  # Monday
        s, e = self.r("last week")
        self.assertEqual(s, datetime(2026, 6, 1))
        self.assertEqual(e, datetime(2026, 6, 8))

    def test_n_days_ago(self):
        s, _ = self.r("3 days ago")
        self.assertEqual(s, datetime(2026, 6, 7))

    def test_last_n_days_is_range_to_now(self):
        s, e = self.r("last 3 days")
        self.assertEqual(s, datetime(2026, 6, 8))
        self.assertGreater(e, NOW)

    def test_month_name(self):
        s, _ = self.r("june 5")
        self.assertEqual(s, datetime(2026, 6, 5))
        s, _ = self.r("december 25")  # future this year → last year
        self.assertEqual(s, datetime(2025, 12, 25))

    def test_iso_forms(self):
        s, e = self.r("2026-06-05")
        self.assertEqual((s, e), (datetime(2026, 6, 5), datetime(2026, 6, 6)))
        s, e = self.r("2026-06")
        self.assertEqual((s, e), (datetime(2026, 6, 1), datetime(2026, 7, 1)))
        s, e = self.r("2026")
        self.assertEqual((s, e), (datetime(2026, 1, 1), datetime(2027, 1, 1)))

    def test_spoken_word_numerals(self):
        # Whisper writes small numbers as words; "the last several minutes"
        # and spoken counts like "five" failed live 2026-07-11.
        s, e = self.r("the last five minutes")
        self.assertEqual(s, NOW - timedelta(minutes=5))
        s, e = self.r("the last several minutes")   # colloquial just-now
        self.assertEqual(s, NOW - timedelta(hours=1))
        s, e = self.r("two hours ago")
        self.assertEqual((s, e), (NOW - timedelta(hours=2),
                                  NOW - timedelta(hours=1)))
        s, e = self.r("the past twenty minutes")
        self.assertEqual(s, NOW - timedelta(minutes=20))

    def test_bare_month_and_since(self):
        # stop 3 (2026-12-20): an agent asked recall for "december" and
        # "since DATE" and got an error
        self.assertEqual(self.r("june"), (datetime(2026, 6, 1), datetime(2026, 7, 1)))
        self.assertEqual(self.r("in may"), (datetime(2026, 5, 1), datetime(2026, 6, 1)))
        self.assertEqual(self.r("december")[0], datetime(2025, 12, 1))  # the most recent
        self.assertEqual(self.r("last june")[0], datetime(2025, 6, 1))
        self.assertEqual(self.r("march 2024"), (datetime(2024, 3, 1), datetime(2024, 4, 1)))
        self.assertEqual(self.r("jun 5th"), (datetime(2026, 6, 5), datetime(2026, 6, 6)))
        s, e = self.r("since june 5")
        self.assertEqual(s, datetime(2026, 6, 5))
        self.assertGreater(e, NOW)
        self.assertEqual(self.r("since last week")[0], datetime(2026, 6, 1))
        with self.assertRaises(ValueError):
            self.r("since tomorrow")
        for bad in ("since " * 2000 + "june", "december 9999", "since since june"):
            with self.assertRaises(ValueError):
                self.r(bad)

    def test_garbage_raises(self):
        with self.assertRaises(ValueError):
            self.r("the day the music died")


if __name__ == "__main__":
    unittest.main()
