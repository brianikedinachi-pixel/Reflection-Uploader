"""Turns a stored reading into what the website needs: a TITLE and a REFLECTION body.

1. Lines that only show Bible verses (e.g. "John 3:16-18", "1st Reading: Isaiah 25:6-10a",
   "Gospel: John chapter 6 verses 51 to 58") are removed. A line is removed only when EVERY word in
   it is a Bible book, a label like "Gospel", or a number, so a normal sentence that mentions a
   verse is never touched.
2. The first line written in CAPITAL LETTERS near the top becomes the title. A day heading above it
   ("32nd Sunday in Ordinary Time Yr A") is dropped.
3. Everything else becomes the reflection. No words are changed.
"""
import re


class FormatError(Exception):
    """The reading can't be split into a title and a reflection."""


_BOOKS = set("""
genesis gen ge gn exodus ex exod leviticus lev lv numbers num nm nb deuteronomy deut dt
joshua josh jos judges judg jgs ruth ru samuel sam sm kings kgs chronicles chron chr
ezra ezr nehemiah neh tobit tob judith jdt esther est esth maccabees macc mc job jb
psalm psalms ps pss psa proverbs prov prv pr ecclesiastes eccl eccles qoh ecc
song songs canticle sg sos wisdom wis sirach sir ecclesiasticus solomon
isaiah isa is jeremiah jer jr lamentations lam baruch bar ezekiel ezek ez ezk daniel dan dn
hosea hos ho joel jl amos am obadiah obad ob jonah jon micah mic mi nahum nah na
habakkuk hab hb zephaniah zeph zep zp haggai hag hg zechariah zech zec zc malachi mal ml
matthew matt mt mark mk mrk luke lk lu john jn joh acts ac apostles romans rom rm ro
corinthians cor galatians gal ephesians eph philippians phil php philemon phlm phm
colossians col thessalonians thess thes th timothy tim titus tit hebrews heb
james jas jm peter pet pt jude jud revelation rev rv apocalypse i ii iii
""".split())

_FILLERS = set("""
first second third reading readings responsorial response resp rd gosp gospel alleluia
acclamation chapter chapters chap ch verse verses vv vs v to and of the from
""".split())

_LABELS = set("rd resp gosp gospel reading readings first second third responsorial psalm alleluia acclamation".split())

_NUMBER = re.compile(r"^\d+[a-z]?$|^\d+(st|nd|rd|th)$")
_NUMBERED_BOOK = re.compile(r"^[123]([a-z]+)$")


def _is_book(token: str) -> bool:
    if token in _BOOKS:
        return True
    m = _NUMBERED_BOOK.match(token)
    return bool(m and m.group(1) in _BOOKS)


# Words that mark a line as the day / season heading (e.g. "32nd Sunday in Ordinary Time Yr A").
_CALENDAR = re.compile(
    r"\b(sunday|monday|tuesday|wednesday|thursday|friday|saturday|ordinary time|advent|lent|lenten|"
    r"easter|christmas|pentecost|epiphany|holy week|solemnity|feast|memorial|week|yr|year\s+[abc12]|cycle)\b",
    re.I,
)


def is_calendar_heading(line: str) -> bool:
    s = line.strip()
    return bool(s) and len(s) <= 90 and bool(_CALENDAR.search(s)) and not s.endswith((".", "?", "!"))


def is_reference_line(line: str) -> bool:
    s = line.strip()
    if not s or len(s) > 220:
        return False
    tokens = [t for t in re.split(r"[^a-z0-9]+", s.lower()) if t]
    if not tokens:
        return False
    # A row of labels such as "1Rd, Resp, 2Rd, Gosp" (no verses at all).
    if len(tokens) >= 2 and all(t in _LABELS or _NUMBER.match(t) for t in tokens) \
            and any(t in ("rd", "resp", "gosp") or t.endswith("rd") and t[:-2].isdigit() for t in tokens):
        return True
    if not any(c.isdigit() for c in s):
        return False
    if not any(_is_book(t) for t in tokens):
        return False
    return all(_is_book(t) or t in _FILLERS or _NUMBER.match(t) for t in tokens)


def _is_caps_title(line: str) -> bool:
    letters = [c for c in line if c.isalpha()]
    return len(letters) >= 3 and line == line.upper()


def format_for_site(text: str):
    """Returns (title, body, notes). Raises FormatError if there is no capital-letter title."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    notes = []

    kept = []
    removed = 0
    for line in lines:
        if is_reference_line(line):
            removed += 1
        else:
            kept.append(line.strip())
    if removed:
        notes.append(f"Removed {removed} verse-reference line(s) before posting")

    candidates = []
    seen = 0
    for index, line in enumerate(kept):
        if not line:
            continue
        seen += 1
        if seen > 8:
            break
        if _is_caps_title(line):
            candidates.append(index)
    if not candidates:
        raise FormatError(
            "No title found: the first 8 lines contain no line written in CAPITAL LETTERS. "
            "Edit the reading on the dashboard so the title is in capitals, then upload again."
        )
    # A capitals line that is only the day's name (FIRST SUNDAY OF ADVENT) is not the title if another follows.
    real = [i for i in candidates if not is_calendar_heading(kept[i])]
    title_index = real[0] if real else candidates[0]

    title = re.sub(r"\s+", " ", kept[title_index]).strip()
    above = [ln for ln in kept[:title_index] if ln]
    heading_lines = [ln for ln in above if is_calendar_heading(ln)]
    keep_above = [ln for ln in kept[:title_index] if not (ln and is_calendar_heading(ln))]
    if heading_lines:
        notes.append(f"Dropped the day heading above the title: {heading_lines[0]}")
    if [ln for ln in keep_above if ln]:
        notes.append("Some lines above the title were kept in the reflection")
    body_lines = keep_above + kept[title_index + 1:]
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(body_lines)).strip()
    if not body:
        raise FormatError("The reading has a title but no reflection text under it.")
    return title, body, notes
