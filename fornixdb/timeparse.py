"""Natural-language time expressions → (start, end) datetime ranges.

Stdlib-only. Understands the phrasings a person uses when asking a memory a
time question: "yesterday", "last thursday", "this week", "3 days ago",
"last 2 weeks", "2 months ago", "last year", "june 5", "20 december", ISO
dates, and ranges of any of these ("june to july", "2026-06-01..2026-06-05").
All returned ranges are half-open [start, end).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from . import clock as _clock

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_MONTH_ABBR = tuple(m[:3] for m in MONTHS)
# a month as written: full or abbreviated ("oct", "sept", "october")
_MONTH_RE = r"(" + "|".join(
    sorted(set(MONTHS) | set(_MONTH_ABBR) | {"sept"}, key=len, reverse=True)) + r")"


# Spoken-word numerals → digits, applied before any pattern matching in BOTH
# parsers. Voice hosts get their phrases from a transcriber, and Whisper
# writes small numbers as WORDS — "remind me in five minutes" reached
# parse_due exactly like that in the 2026-07-11 live demo and fell through to
# ValueError while typed "in 2 minutes" worked. Whole words only; compounds
# ("twenty-five", "twenty five") collapse first so the tens word isn't
# swallowed alone.
_ONES = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
         "six": 6, "seven": 7, "eight": 8, "nine": 9}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50}
_SINGLES = {**_ONES, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
            "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
            "eighteen": 18, "nineteen": 19, **_TENS}
_COMPOUND_RE = re.compile(
    r"\b(" + "|".join(_TENS) + r")[-\s](" + "|".join(_ONES) + r")\b")
_SINGLE_RE = re.compile(r"\b(" + "|".join(_SINGLES) + r")\b")


def _digitize(t: str) -> str:
    t = _COMPOUND_RE.sub(
        lambda m: str(_TENS[m.group(1)] + _ONES[m.group(2)]), t)
    return _SINGLE_RE.sub(lambda m: str(_SINGLES[m.group(1)]), t)


_WEEKDAY_ABBR = re.compile(r"\b(mon|tues?|wed|thur?s?|fri|sat|sun)\b\.?")
_DAY_FIRST = re.compile(r"(?<!\S)(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTH_RE + r"\b\.?")
_SLASHED = re.compile(r"(?<!\S)(\d{1,2})/(\d{1,2})/(\d{4})(?!\S)")


def _plain_dates(t: str) -> str:
    """Other ways to write a day, as the one the parsers know: "fri" -> "friday",
    "20 december" -> "december 20", "12/23/2026" -> "2026-12-23". A slashed
    date that could be either of two days is left alone, and so refused."""
    def slashed(m):
        a, b, year = int(m[1]), int(m[2]), m[3]
        if a <= 12 and b <= 12 and a != b:
            return m[0]
        month, day = (b, a) if a > 12 else (a, b)
        return f"{year}-{month:02}-{day:02}"
    t = _WEEKDAY_ABBR.sub(lambda m: next(d for d in WEEKDAYS if d.startswith(m[1][:3])), t)
    return _SLASHED.sub(slashed, _DAY_FIRST.sub(r"\2 \1", t))


def parse_iso(text: str) -> datetime:
    """An ISO date or timestamp as the store's wall-clock time (clock.py), without a
    zone: that is how every time in a store is written and compared. "Z" and
    offsets are converted. Raises ValueError for anything else."""
    t = text.strip()
    if t[-1:] in ("Z", "z"):                 # Python 3.10 does not read a "Z"
        t = t[:-1] + "+00:00"
    d = datetime.fromisoformat(t)
    if d.tzinfo is not None:
        try:
            d = d.astimezone(_clock.zone()).replace(tzinfo=None)
        except (OverflowError, OSError):
            raise ValueError(f"That date is out of range: {text!r}") from None
    return d


def parse_event(text: str, now: datetime | None = None) -> datetime:
    """The single moment a time names, for WRITING when something happened: an
    ISO time, or a phrase as recall takes it ("yesterday 3pm", "last friday",
    "2 hours ago"), whose start is meant."""
    try:
        return parse_iso(text)
    except ValueError:
        pass
    m = re.fullmatch(r"(.+?)(?:\s+at)?\s+(noon|midnight|\d{1,2}(?::\d{2})?\s*"
                     r"(?:am|pm|a\.m\.|p\.m\.)?)", text.strip().lower())
    clock = _parse_clock(m.group(2)) if m else None
    if clock:
        try:
            start, _ = parse_when(m.group(1), now)
            return start.replace(hour=clock[0], minute=clock[1],
                                 second=0, microsecond=0)
        except ValueError:
            pass
    return parse_when(text, now)[0].replace(microsecond=0)


def _day(d: datetime) -> tuple[datetime, datetime]:
    start = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def _week_start(d: datetime) -> datetime:
    start = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return start - timedelta(days=start.weekday())  # Monday


def parse_when(text: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Parse a natural time phrase into a [start, end) datetime range.

    Raises ValueError for phrases it does not understand (a date out of
    range included).
    """
    try:
        return _parse_when(text, now)
    except OverflowError:
        raise ValueError(f"That date is out of range: {text!r}") from None


def _months_back(d: datetime, n: int) -> datetime:
    """The same day `n` months earlier, or that month's last day."""
    y, m = divmod(d.year * 12 + d.month - 1 - n, 12)
    if y < 1:
        raise OverflowError
    first = d.replace(year=y, month=m + 1, day=1)
    last = ((first + timedelta(days=32)).replace(day=1) - timedelta(days=1)).day
    return first.replace(day=min(d.day, last))


def _range(a: str, b: str, now: datetime, text: str) -> tuple[datetime, datetime]:
    """From the start of `a` to the end of `b`. A side that names a month or a
    day without its year takes it from the other: "december 28 to january 3"."""
    named = _MONTH_RE + r"\.?(?: (\d{1,2})(?!\d)(?:st|nd|rd|th)?)?"
    bare = r"(\d{1,2})(?:st|nd|rd|th)?"
    a, b = (re.sub(r"^(?:on|in) ", "", s) for s in (a, b))
    if re.search(r" (?:to|until|till|through|and|-|\u2013) |\.\.|\bsince ", f"{a} , {b}"):
        raise ValueError(f"Don't understand time expression: {text!r}")
    first, last = re.match(named, a), re.match(named, b)
    if first and first[2] and (m := re.fullmatch(bare + r"(,? \d{4})?", b)):   # "june 5 to 10"
        month = first[1]
        if int(m[1]) < int(first[2]) and not m[2]:                  # "december 30 to 2"
            month = MONTHS[(_MONTH_ABBR.index(month[:3]) + 1) % 12]
        b = f"{month} {m[1]}{m[2] or ''}"
    elif last and last[2] and (m := re.fullmatch(bare, a)):         # "5 to 10 june"
        a = f"{last[1]} {m[1]}"
    year_of = lambda s: (m := re.fullmatch(r".*\b(\d{4})(?:-\d\d){0,2}", s)) and int(m[1])
    # the year turns inside a range only when its last month is the earlier one:
    # "june 10 to june 5" is a mistake, not a year
    if re.fullmatch(named, a) and year_of(b):
        end = _parse_when(b, now)[1]
        start = _parse_when(f"{a} {year_of(b)}", now)[0]
        if start >= end and start.month > (end - timedelta(days=1)).month:
            start = _parse_when(f"{a} {year_of(b) - 1}", now)[0]
    else:
        start = _parse_when(a, now)[0]
        if re.fullmatch(named, b):
            end = _parse_when(f"{b} {start.year}", now)[1]
            if end <= start and (end - timedelta(days=1)).month < start.month:
                begin, end = _parse_when(f"{b} {start.year + 1}", now)
                if not (first or year_of(a)) and begin > now:       # "last week to june"
                    end = start
        else:
            end = _parse_when(b, now)[1]
            if end <= start and b in WEEKDAYS and a in WEEKDAYS:    # "monday to friday"
                end += timedelta(days=7)
    if end <= start:
        raise ValueError(f"That range ends before it starts: {text!r}")
    return start, end


def _parse_when(text: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or _clock.now()
    t = _plain_dates(_digitize(re.sub(r"\s+", " ", text.strip().lower())))

    # "june 5-10", "5-10 june": as if written with spaces
    t = re.sub(r"\b(" + _MONTH_RE + r"\.? \d{1,2}(?:st|nd|rd|th)?)[-\u2013](?=\d{1,2}\b(?!-)|" + _MONTH_RE + ")",
               r"\1 - ", t)
    t = re.sub(r"^(\d{1,2})[-\u2013](\d{1,2}) " + _MONTH_RE + r"\b", r"\1 - \3 \2", t)
    m = (re.fullmatch(r"between (.+?) and (.+)", t)
         or re.fullmatch(r"(?:from |since )?(.+?)(?: (?:to|until|till|through|-|\u2013) | ?\.\. ?)(.+)", t))
    if m:
        return _range(m[1], m[2], now, text)

    # "since june 5" / "since last week": from the start of that time until now
    m = re.fullmatch(r"since\s+(.+)", t)
    if m and not m.group(1).startswith("since"):
        start, _ = _parse_when(m.group(1), now)
        if start > now:
            raise ValueError(f"That time is in the future: {text!r}")
        return start, now + timedelta(seconds=1)

    t = re.sub(r"^(?:on|in|during) (?=" + _MONTH_RE + "|" + "|".join(WEEKDAYS) + r"|\d{4}\b)", "", t)

    if t in ("today",):
        return _day(now)
    if t == "yesterday":
        return _day(now - timedelta(days=1))

    # parts of days — windows match how people use the words, not the clock
    # date: "last night" includes the small hours of TODAY (a 2am session
    # belongs to last night), so it runs yesterday 17:00 → today 06:00
    day0, _ = _day(now)
    if t in ("last night", "yesterday evening", "last evening"):
        return day0 - timedelta(hours=7), day0 + timedelta(hours=6)
    if t in ("tonight", "this evening"):
        return day0 + timedelta(hours=17), day0 + timedelta(hours=30)
    if t == "this morning":
        return day0, day0 + timedelta(hours=12)
    if t == "this afternoon":
        return day0 + timedelta(hours=12), day0 + timedelta(hours=17)
    if t == "yesterday morning":
        return day0 - timedelta(hours=24), day0 - timedelta(hours=12)
    if t == "yesterday afternoon":
        return day0 - timedelta(hours=12), day0 - timedelta(hours=7)

    # sub-day windows — the phrasings people use for "what just happened".
    # All run UP TO now (+1s so the half-open range includes this instant).
    soon = now + timedelta(seconds=1)
    if t in ("earlier today", "earlier in the day", "today so far",
             "so far today", "so far", "today so far now"):
        return day0, soon
    if t in ("past hour", "last hour", "the past hour", "the last hour",
             "in the past hour", "this past hour", "within the last hour",
             "just now", "a moment ago", "recently", "right now"):
        return now - timedelta(hours=1), soon
    # "the last minute" / "the past few minutes" — colloquial just-now, not a
    # literal 60s (asked live 2026-07-10 and it fell through to ValueError)
    if re.fullmatch(
            r"(?:in\s+|within\s+)?(?:the\s+)?(?:last|past)\s+"
            r"(?:minute|moment|(?:few|couple|several)(?:\s+of)?\s+(?:minutes|moments))",
            t):
        return now - timedelta(hours=1), soon
    # "past 2 hours" / "last 30 minutes" — range ending now
    m = re.fullmatch(
        r"(?:in\s+)?(?:the\s+)?(?:last|past)\s+(\d+)\s+(hour|hr|minute|min)s?", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = timedelta(hours=n) if unit in ("hour", "hr") else timedelta(minutes=n)
        return now - delta, soon
    # "2 hours ago" / "30 minutes ago" — that single hour/minute window
    m = re.fullmatch(r"(?:an?\s+|(\d+)\s+)(hour|hr|minute|min)s?\s+ago", t)
    if m:
        n = int(m.group(1)) if m.group(1) else 1
        if m.group(2) in ("hour", "hr"):
            return now - timedelta(hours=n), now - timedelta(hours=n - 1)
        return now - timedelta(minutes=n), now - timedelta(minutes=n - 1)

    # future windows — the query side of prospective memory ("what's coming
    # up tomorrow?" over reminder rows, whose event_time is their due time)
    if t == "tomorrow":
        return _day(now + timedelta(days=1))
    if t == "tomorrow morning":
        return day0 + timedelta(hours=24), day0 + timedelta(hours=36)
    if t == "tomorrow afternoon":
        return day0 + timedelta(hours=36), day0 + timedelta(hours=41)
    if t in ("tomorrow evening", "tomorrow night"):
        return day0 + timedelta(hours=41), day0 + timedelta(hours=54)
    if t == "next week":
        start = _week_start(now) + timedelta(days=7)
        return start, start + timedelta(days=7)
    if t == "next month":
        this_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = (this_start + timedelta(days=32)).replace(day=1)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return start, nxt
    if t in ("upcoming", "coming up", "soon", "later", "the future"):
        return now, now + timedelta(days=7)

    if t == "this week":
        start = _week_start(now)
        return start, start + timedelta(days=7)
    if t == "last week":
        start = _week_start(now) - timedelta(days=7)
        return start, start + timedelta(days=7)
    if t == "this month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return start, nxt
    if t == "last month":
        this_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = (this_start - timedelta(days=1)).replace(day=1)
        return start, this_start

    if t in ("last weekend", "past weekend", "this weekend"):
        start = _week_start(now) + timedelta(days=5 if t.startswith("this") else -2)
        return start, start + timedelta(days=2)
    if t in ("this year", "last year"):
        year = now.year - (t == "last year")
        return datetime(year, 1, 1), datetime(year + 1, 1, 1)
    # "2 months ago" / "a year ago": that whole month or year
    m = re.fullmatch(r"(an?|\d{1,4}) (month|year)s? ago", t)
    if m:
        n = int(m[1]) if m[1].isdigit() else 1
        if m[2] == "year":
            return _parse_when(f"{now.year - n:04}", now)
        start = _months_back(now, n).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return start, (start + timedelta(days=32)).replace(day=1)
    # "last 3 months" / "past year": up to now
    m = re.fullmatch(r"(?:in )?(?:the )?(?:last|past) (?:(\d{1,4}) )?(month|year)s?", t)
    if m and (m[1] or "past" in t or "the " in t):
        n = int(m[1] or 1) * (12 if m[2] == "year" else 1)
        return _day(_months_back(now, n))[0], now + timedelta(seconds=1)

    # "last thursday" / bare weekday ("thursday" = most recent one, incl. today)
    m = re.fullmatch(r"(?:last\s+)?(" + "|".join(WEEKDAYS) + r")", t)
    if m:
        target = WEEKDAYS.index(m.group(1))
        delta = (now.weekday() - target) % 7
        if t.startswith("last") and delta == 0:
            delta = 7
        return _day(now - timedelta(days=delta))

    # "3 days ago", "2 weeks ago"
    m = re.fullmatch(r"(\d+)\s+(day|week)s?\s+ago", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        days = n * (7 if unit == "week" else 1)
        if unit == "week":
            start, _ = _day(now - timedelta(days=days))
            return start, start + timedelta(days=7)
        return _day(now - timedelta(days=days))

    # "last 3 days", "past 2 weeks" — range ending now
    m = re.fullmatch(r"(?:last|past)\s+(\d+)\s+(day|week)s?", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        days = n * (7 if unit == "week" else 1)
        start, _ = _day(now - timedelta(days=days - 1))
        return start, now + timedelta(seconds=1)

    # "december" / "in december" / "last december" / "december 2026": the whole
    # month; a bare name means the most recent one (this month included)
    m = re.fullmatch(r"(?:in\s+|during\s+)?(last\s+)?" + _MONTH_RE
                     + r"\.?(?:,?\s+(\d{4}))?", t)
    if m:
        month = _MONTH_ABBR.index(m.group(2)[:3]) + 1
        year = int(m.group(3)) if m.group(3) else now.year
        if not m.group(3) and (month > now.month or (m.group(1) and month == now.month)):
            year -= 1
        start = datetime(year, month, 1)
        return start, (start + timedelta(days=32)).replace(day=1)

    # "june 5" / "jun 5th" / "june 5 2026"
    m = re.fullmatch(_MONTH_RE + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", t)
    if m:
        month = _MONTH_ABBR.index(m.group(1)[:3]) + 1
        day = int(m.group(2))
        year = int(m.group(3)) if m.group(3) else now.year
        if m.group(3):
            return _day(datetime(year, month, day))
        for y in range(year, year - 9, -1):     # "june 5" said in january is last year's;
            try:                                # "feb 29" is the last one there was
                d = datetime(y, month, day)
            except ValueError:
                continue
            if d <= now:
                return _day(d)
        raise ValueError(f"There is no such date: {text!r}")

    # ISO date or prefix: 2026, 2026-06, 2026-06-05
    m = re.fullmatch(r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", t)
    if m:
        year = int(m.group(1))
        if m.group(3):
            return _day(datetime(year, int(m.group(2)), int(m.group(3))))
        if m.group(2):
            start = datetime(year, int(m.group(2)), 1)
            nxt = (start + timedelta(days=32)).replace(day=1)
            return start, nxt
        return datetime(year, 1, 1), datetime(year + 1, 1, 1)

    # full ISO timestamp
    try:
        d = parse_iso(text)
        return _day(d)
    except ValueError:
        pass

    raise ValueError(f"Don't understand time expression: {text!r}")


# ---- prospective time: when should a reminder come back? ---------------------

# Clock defaults for day-part words when a reminder names no time — chosen to
# match how people mean them ("tomorrow morning" ≈ start of the working day).
MORNING_H, AFTERNOON_H, EVENING_H = 9, 15, 19

_CLOCK = re.compile(
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?", re.IGNORECASE)


def _parse_clock(s: str) -> tuple[int, int] | None:
    """'3pm' / '3:30 pm' / '15:00' / 'noon' / 'midnight' → (hour, minute)."""
    s = s.strip().lower()
    if s == "noon":
        return 12, 0
    if s == "midnight":
        return 0, 0
    m = _CLOCK.fullmatch(s)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    mer = (m.group(3) or "").replace(".", "")
    if mer == "pm" and hour != 12:
        hour += 12
    elif mer == "am" and hour == 12:
        hour = 0
    elif not mer and not m.group(2):
        return None    # bare "3" is ambiguous — require am/pm or a ':'
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def parse_due(text: str, now: datetime | None = None) -> datetime:
    """Parse a FUTURE natural time phrase into the single datetime it names —
    the prospective twin of `parse_when`. Understands "in 20 minutes",
    "tomorrow", "tomorrow morning", "tonight", "friday at 3pm", "at 9am",
    "next week", "june 5", and ISO stamps. A clock time already past today
    rolls forward ("at 9am" said at noon → tomorrow 9am): a reminder is
    always in the future. Raises ValueError for phrases it doesn't
    understand, or an explicit timestamp in the past.
    """
    now = now or _clock.now()
    t = _plain_dates(_digitize(re.sub(r"\s+", " ", text.strip().lower())))
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)

    # relative: "in 20 minutes", "in an hour", "in a few minutes",
    # "in half an hour" — never rolled, they're future by construction
    m = re.fullmatch(
        r"in (?:about )?(\d{1,6}(?:\.\d{1,3})?|an?|a few|a couple(?: of)?|several|half an?) "
        r"(minute|min|hour|hr|day|week)s?", t)
    if m:
        word, unit = m.group(1), m.group(2)
        n = {"a": 1.0, "an": 1.0, "a few": 3.0, "several": 5.0,
             "a couple": 2.0, "a couple of": 2.0,
             "half an": 0.5, "half a": 0.5}.get(word)
        if n is None:
            n = float(word)
        per = {"minute": 60, "min": 60, "hour": 3600, "hr": 3600,
               "day": 86400, "week": 7 * 86400}[unit]
        try:
            return now + timedelta(seconds=n * per)
        except OverflowError:
            raise ValueError(f"That is too far away: {text!r}") from None

    # "in 2 months": the same day and time of that month, or its last day
    # when the month is shorter
    m = re.fullmatch(r"in (?:about )?(\d{1,3}|a|a few|a couple(?: of)?|several) "
                     r"months?", t)
    if m:
        n = {"a": 1, "a few": 3, "several": 5,
             "a couple": 2, "a couple of": 2}.get(m.group(1))
        months = now.month - 1 + (int(m.group(1)) if n is None else n)
        first = now.replace(year=now.year + months // 12,
                            month=months % 12 + 1, day=1)
        last = ((first + timedelta(days=32)).replace(day=1) - timedelta(days=1)).day
        return first.replace(day=min(now.day, last))

    # optional trailing clock: "<phrase> at 3pm" (or "<phrase> 3pm")
    when_part, clock = t, None
    m = re.fullmatch(r"(.*?)(?:\s+at)?\s+"
                     r"(noon|midnight|\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)?)",
                     t)
    if m and m.group(1):
        maybe = _parse_clock(m.group(2))
        if maybe:
            when_part, clock = m.group(1).strip(), maybe

    def at(day: datetime, default_hour: int) -> datetime:
        h, mi = clock if clock else (default_hour, 0)
        return day.replace(hour=h, minute=mi, second=0, microsecond=0)

    when_part = re.sub(r"^(?:on|this)\s+", "", when_part)

    # "5pm tomorrow" / "9:30 friday": the clock said first
    if clock is None:
        m = re.fullmatch(r"(?:at )?(noon|midnight|\d{1,2}(?::\d{2})?\s*"
                         r"(?:am|pm|a\.m\.|p\.m\.)?)\s+(?:on )?(.+)", when_part)
        maybe = _parse_clock(m.group(1)) if m else None
        if maybe:
            when_part, clock = m.group(2).strip(), maybe

    if when_part == "today":
        if clock is None:
            raise ValueError(f"Say a time of day with 'today': {text!r} "
                             "(for example 'today at 5pm')")
        due = at(day0, MORNING_H)
        if due <= now:
            raise ValueError(f"That time is in the past: {text!r}")
        return due
    if when_part == "tomorrow":
        return at(day0 + timedelta(days=1), MORNING_H)
    if when_part == "tomorrow morning":
        return at(day0 + timedelta(days=1), MORNING_H)
    if when_part == "tomorrow afternoon":
        return at(day0 + timedelta(days=1), AFTERNOON_H)
    if when_part in ("tomorrow evening", "tomorrow night"):
        return at(day0 + timedelta(days=1), EVENING_H)
    if when_part in ("tonight", "evening"):
        due = at(day0, EVENING_H)
        return due if due > now else now + timedelta(hours=1)
    if when_part in ("morning", "afternoon"):
        due = at(day0, MORNING_H if when_part == "morning" else AFTERNOON_H)
        return due if due > now else due + timedelta(days=1)

    # "friday" / "next friday" [at 3pm] — the NEXT occurrence, never today
    m = re.fullmatch(r"(?:next )?(" + "|".join(WEEKDAYS) + r")"
                     r"(?: (morning|afternoon|evening|night))?", when_part)
    if m:
        ahead = (WEEKDAYS.index(m.group(1)) - now.weekday()) % 7 or 7
        hour = {"afternoon": AFTERNOON_H, "evening": EVENING_H,
                "night": EVENING_H}.get(m.group(2), MORNING_H)
        return at(day0 + timedelta(days=ahead), hour)

    if when_part == "next week":
        return at(_week_start(now) + timedelta(days=7), MORNING_H)
    if when_part == "next month":
        this_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return at((this_start + timedelta(days=32)).replace(day=1), MORNING_H)

    # "june 5" / "oct 28th" / "october 28, 2026" [at 3pm]. Without a year it
    # is the next such date; with one it must be in the future. Abbreviated
    # months are how people (and AIs) write dates, and a reminder rejected for
    # its spelling is a reminder lost.
    m = re.fullmatch(_MONTH_RE + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?"
                     r"(?:,?\s+(\d{4}))?", when_part)
    if m:
        month, dom = _MONTH_ABBR.index(m.group(1)[:3]) + 1, int(m.group(2))
        # without a year: the next time that date exists (Feb 29 waits for
        # a leap year); a date no year has is said plainly
        years = [int(m.group(3))] if m.group(3) else range(now.year, now.year + 9)
        for year in years:
            try:
                due = at(datetime(year, month, dom), MORNING_H)
            except ValueError:
                continue
            if due > now:
                return due
            if m.group(3):
                raise ValueError(f"That time is in the past: {text!r}")
        raise ValueError(f"There is no such date: {text!r}")

    # "2026-10-28 9am" / "2026-10-28 at 15:30": an ISO date with a spoken
    # clock. fromisoformat below takes only a pure ISO stamp.
    if clock and re.fullmatch(r"\d{4}-\d{2}-\d{2}", when_part):
        due = at(datetime.fromisoformat(when_part), MORNING_H)
        if due <= now:
            raise ValueError(f"That time is in the past: {text!r}")
        return due

    # bare clock time: "at 9am" / "9am" / "15:30" — today, rolled if past
    if clock and when_part in ("", "at"):
        due = at(day0, MORNING_H)
        return due if due > now else due + timedelta(days=1)
    maybe = _parse_clock(t)
    if maybe:
        clock = maybe
        due = at(day0, MORNING_H)
        return due if due > now else due + timedelta(days=1)

    # explicit ISO date or timestamp — must actually be in the future
    try:
        d = parse_iso(text)
        if len(text.strip()) <= 10:               # bare date → default morning
            d = d.replace(hour=MORNING_H)
        if d <= now:
            raise ValueError(f"That time is in the past: {text!r}")
        return d
    except ValueError as e:
        if "in the past" in str(e):
            raise

    raise ValueError(f"Don't understand when {text!r} is — try 'in 20 minutes', "
                     "'tomorrow morning', 'friday at 3pm', or an exact time")
