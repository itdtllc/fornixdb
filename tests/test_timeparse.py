import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import unittest
from datetime import datetime, timedelta

from fornixdb.timeparse import parse_due, parse_when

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

    def test_ranges(self):
        d = datetime
        for text, want in {
            "june to july": (d(2026, 6, 1), d(2026, 8, 1)),
            "2026-05-17..2026-05-19": (d(2026, 5, 17), d(2026, 5, 20)),
            "2026-05-17 - 2026-05-19": (d(2026, 5, 17), d(2026, 5, 20)),
            "between dec 20 and jan 2": (d(2025, 12, 20), d(2026, 1, 3)),
            "from december 28 to january 3 2025": (d(2024, 12, 28), d(2025, 1, 4)),
            "june 5 2025 to june 10": (d(2025, 6, 5), d(2025, 6, 11)),
            "june 5 to 8": (d(2026, 6, 5), d(2026, 6, 9)),
            "monday to friday": (d(2026, 6, 8), d(2026, 6, 13)),
            "last week to yesterday": (d(2026, 6, 1), d(2026, 6, 10)),
            "since june 5 until june 8": (d(2026, 6, 5), d(2026, 6, 9)),
            "june 5 to 10, 2025": (d(2025, 6, 5), d(2025, 6, 11)),
            "june 5-8": (d(2026, 6, 5), d(2026, 6, 9)),
            "june 5-june 8": (d(2026, 6, 5), d(2026, 6, 9)),
            "5 to 8 june": (d(2026, 6, 5), d(2026, 6, 9)),
            "5-8 june 2025": (d(2025, 6, 5), d(2025, 6, 9)),
            "december 30 to 2": (d(2025, 12, 30), d(2026, 1, 3)),
            "2025-12-28 to january 3": (d(2025, 12, 28), d(2026, 1, 4)),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(self.r(text), want)
        for bad in ("yesterday to last week", "june to", "to june", "2026-06-05..2026-06-01",
                    "a to b", "june to july to august", "june 5 to 99", "may 2026 to 5", "june 5 to june 1", "8 to 5 june",
                    "june 10 to june 5 2025", "june 5 2025 to june 1", "yesterday to june 5",
                    "last week to may", "yesterday to monday", "june to " * 3000 + "june", "since june to since may", "-", "..", "between and"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.r(bad)

    def test_dates_as_people_write_them(self):
        d = datetime
        for text, want in {
            "20 december": (d(2025, 12, 20), d(2025, 12, 21)),
            "3rd of may 2024": (d(2024, 5, 3), d(2024, 5, 4)),
            "in june 5": (d(2026, 6, 5), d(2026, 6, 6)),
            "on tue": (d(2026, 6, 9), d(2026, 6, 10)),
            "12/23/2025": (d(2025, 12, 23), d(2025, 12, 24)),
            "23/12/2025": (d(2025, 12, 23), d(2025, 12, 24)),
            "feb 29": (d(2024, 2, 29), d(2024, 3, 1)),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(self.r(text), want)
        for bad in ("1/2/2026", "13/13/2026", "30 february", "feb 30"):    # 1/2: which of two days?
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.r(bad)

    def test_months_years_and_weekends(self):
        d, soon = datetime, NOW + timedelta(seconds=1)
        for text, want in {
            "this year": (d(2026, 1, 1), d(2027, 1, 1)),
            "last year": (d(2025, 1, 1), d(2026, 1, 1)),
            "a month ago": (d(2026, 5, 1), d(2026, 6, 1)),
            "six months ago": (d(2025, 12, 1), d(2026, 1, 1)),
            "2 years ago": (d(2024, 1, 1), d(2025, 1, 1)),
            "last 3 months": (d(2026, 3, 10), soon),
            "the past year": (d(2025, 6, 10), soon),
            "last weekend": (d(2026, 6, 6), d(2026, 6, 8)),
            "this weekend": (d(2026, 6, 13), d(2026, 6, 15)),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(self.r(text), want)
        self.assertEqual(parse_when("last month", d(2026, 3, 31))[0], d(2026, 2, 1))
        self.assertEqual(parse_when("last 1 month", d(2026, 3, 31))[0], d(2026, 2, 28))
        for bad in ("9999 years ago", "last 9999 years"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.r(bad)

    def test_around_new_year(self):
        d = datetime
        eve, day = d(2026, 12, 31, 23, 30), d(2027, 1, 1, 0, 10)
        for text, now, start in (
            ("december", eve, d(2026, 12, 1)), ("december", day, d(2026, 12, 1)),
            ("last december", eve, d(2025, 12, 1)), ("last december", day, d(2026, 12, 1)),
            ("january", eve, d(2026, 1, 1)), ("january", day, d(2027, 1, 1)),
            ("last month", day, d(2026, 12, 1)), ("last year", day, d(2026, 1, 1)),
            ("a month ago", day, d(2026, 12, 1)), ("dec 28 to jan 3", eve, d(2026, 12, 28)),
            ("dec 28 to jan 3", day, d(2026, 12, 28)), ("last week", day, d(2026, 12, 21)),
        ):
            with self.subTest(text=text, now=now):
                self.assertEqual(parse_when(text, now)[0], start)
        self.assertEqual(parse_when("dec 28 to jan 3", day)[1], d(2027, 1, 4))
        self.assertEqual(parse_due("2 january", eve), d(2027, 1, 2, 9))
        self.assertEqual(parse_due("fri at 3pm", eve), d(2027, 1, 1, 15))

    def test_garbage_raises(self):
        with self.assertRaises(ValueError):
            self.r("the day the music died")


if __name__ == "__main__":
    unittest.main()
