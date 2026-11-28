"""The 'sieve': decides which file in the folder is the reading for a given day.

The rule (modified times are NOT used to decide, and the Church's calendar is not used):
  A file qualifies only if its NAME contains the target day's exact date: the day number AND
  the month, for example "Sunday 29 Nov", "Sun 29th November 2026", "Nov 29", "29-11-2026".
  If the name also mentions a weekday, it must be the target day's weekday.
  Numbers that are not tied to the month ("32nd Sunday in Ordinary Time") never count as a date.
  If two files carry the same date, the one modified last is used.
"""
import re
from datetime import date, datetime, timedelta

from config import TZ

WEEKDAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

WEEKDAY_ABBREVIATIONS = {
    0: ["mon"],
    1: ["tue", "tues"],
    2: ["wed"],
    3: ["thu", "thur", "thurs"],
    4: ["fri"],
    5: ["sat"],
    6: ["sun"],
}

MONTHS = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
]
MONTH_SHORT = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def parse_drive_time(value: str) -> datetime:
    """Drive gives UTC like 2026-11-28T16:03:21.123Z; convert to local time."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(TZ)


def search_since(target: date) -> datetime:
    """Only used to keep the Drive listing short (30 days back). It is not a filter on the reading."""
    return datetime.combine(target - timedelta(days=30), datetime.min.time(), tzinfo=TZ)


def weekdays_in_name(name: str) -> set:
    lowered = name.lower()
    words = set(re.findall(r"[a-z]+", lowered))
    found = set()
    for index, full_name in enumerate(WEEKDAY_NAMES):
        if full_name in lowered or any(a in words for a in WEEKDAY_ABBREVIATIONS[index]):
            found.add(index)
    return found


def _month_pattern(month: int) -> str:
    full, short = MONTHS[month - 1], MONTH_SHORT[month - 1]
    extra = "|sept" if month == 9 else ""
    names = f"{full}|{short}{extra}"
    return rf"(?:{names})"


def has_date(name: str, target: date) -> bool:
    """True if `name` contains the target's day number together with its month."""
    lowered = name.lower()
    day = target.day
    d = rf"0?{day}(?!\d)"
    suffix = r"(?:st|nd|rd|th)?"
    month = _month_pattern(target.month)
    patterns = [
        rf"(?<!\d){d}{suffix}\s*[,.\-]?\s*(?:of\s+)?{month}\b",   # 29 Nov, 29th of November
        rf"\b{month}\.?\s*[,.\-]?\s*{d}{suffix}",                # Nov 29, November 29th
        rf"(?<!\d){d}\s*[/.\-]\s*0?{target.month}(?!\d)",         # 29/11, 29-11-2026
    ]
    return any(re.search(p, lowered) for p in patterns)


def _fmt(moment: datetime) -> str:
    return moment.strftime("%a %d %b %H:%M")


def choose_file(files: list, target: date, start=None):
    """Returns (chosen_file_or_None, notes). `start` is accepted for compatibility and ignored."""
    wanted = target.weekday()
    label = f"{WEEKDAY_NAMES[wanted].title()} {target.day} {target:%b}"
    matches, notes = [], []

    for f in files:
        if not has_date(f["name"], target):
            notes.append(f"Ignored '{f['name']}': no '{target.day} {target:%b}' in the name")
            continue
        days = weekdays_in_name(f["name"])
        if days and wanted not in days:
            notes.append(f"Ignored '{f['name']}': weekday in the name doesn't match {label}")
            continue
        matches.append(f)

    if not matches:
        return None, notes
    matches.sort(key=lambda f: parse_drive_time(f["modifiedTime"]), reverse=True)
    return matches[0], notes
