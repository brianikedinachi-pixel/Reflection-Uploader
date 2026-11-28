"""The 'sieve': decides which file in the folder is the reading for a given day.

The rule (names are NOT matched against the Church's calendar or against numbers):
  1. The file must have been modified after 5 p.m. (WINDOW_START_HOUR) on the day before the target day.
     Anything modified earlier, even at 4:59 p.m., is ignored.
  2. The file name must contain the target day's weekday ("Tuesday", or "Tue" as a whole word).
     A name that mentions a different weekday only is ignored.
  3. If several files qualify, the most recently modified one wins.
"""
import re
from datetime import date, datetime, time, timedelta

from config import TZ, WINDOW_START_HOUR

WEEKDAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

# Short spellings are only accepted as whole words ("Tue 28", "Tue_reading"),
# so "tuesday" matches anywhere but "tue" can't match inside "statue".
WEEKDAY_ABBREVIATIONS = {
    0: ["mon"],
    1: ["tue", "tues"],
    2: ["wed"],
    3: ["thu", "thur", "thurs"],
    4: ["fri"],
    5: ["sat"],
    6: ["sun"],
}


def parse_drive_time(value: str) -> datetime:
    """Drive gives UTC like 2026-11-28T16:03:21.123Z; convert to local time."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(TZ)


def window_start(target: date) -> datetime:
    """Files must be modified after 5 p.m. (WINDOW_START_HOUR) on the day before `target`."""
    return datetime.combine(target - timedelta(days=1), time(WINDOW_START_HOUR), tzinfo=TZ)


def weekdays_in_name(name: str) -> set:
    lowered = name.lower()
    words = set(re.findall(r"[a-z]+", lowered))
    found = set()
    for index, full_name in enumerate(WEEKDAY_NAMES):
        if full_name in lowered or any(a in words for a in WEEKDAY_ABBREVIATIONS[index]):
            found.add(index)
    return found


def _fmt(moment: datetime) -> str:
    return moment.strftime("%a %d %b %H:%M")


def choose_file(files: list, target: date, start: datetime = None):
    """
    Returns (chosen_file_or_None, notes).

    `start` defaults to 5 p.m. the day before `target`. Look-ahead days (tomorrow, the day
    after) pass today's `start`, because their files are uploaded before 5 p.m. the day
    before them. There is no upper limit: a late upload picked up on a retry still counts.
    """
    start = start or window_start(target)
    wanted = target.weekday()
    day = WEEKDAY_NAMES[wanted].title()
    eligible, notes = [], []

    for f in files:
        modified = parse_drive_time(f["modifiedTime"])
        days = weekdays_in_name(f["name"])
        if modified < start:
            notes.append(f"Ignored '{f['name']}': modified {_fmt(modified)}, before the {_fmt(start)} cut-off")
        elif wanted not in days:
            notes.append(f"Ignored '{f['name']}': name doesn't mention {day}")
        else:
            ambiguous = len(days) > 1  # a name that mentions two weekdays ranks below one that mentions only this day
            eligible.append((ambiguous, -modified.timestamp(), f))

    if not eligible:
        return None, notes
    eligible.sort(key=lambda item: item[:2])
    chosen = eligible[0][2]
    notes.append(f"Chose '{chosen['name']}' for {day} (newest match, modified {_fmt(parse_drive_time(chosen['modifiedTime']))})")
    return chosen, notes
