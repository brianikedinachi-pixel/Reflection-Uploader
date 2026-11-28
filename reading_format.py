"""Turns a stored reading into what the website needs: a TITLE and a REFLECTION body.

1. Lines that only show Bible verses (e.g. "John 3:16-18", "1st Reading: Isaiah 25:6-10a",
   "Gospel: John chapter 6 verses 51 to 58") are removed. A line is removed only when EVERY word in
   it is a Bible book, a label like "Gospel", or a number, so a normal sentence that mentions a
   verse is never touched.
2. The first line written in CAPITAL LETTERS near the top becomes the title.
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
    if not any(t in _BOOKS and not t.isdigit() for t in tokens):
        return False
    return all(t in _BOOKS or t in _FILLERS or _NUMBER.match(t) for t in tokens)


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

    seen = 0
    title_index = None
    for index, line in enumerate(kept):
        if not line:
            continue
        seen += 1
        if seen > 8:
            break
        if _is_caps_title(line):
            title_index = index
            break
    if title_index is None:
        raise FormatError(
            "No title found: the first 8 lines contain no line written in CAPITAL LETTERS. "
            "Edit the reading on the dashboard so the title is in capitals, then upload again."
        )

    title = re.sub(r"\s+", " ", kept[title_index]).strip()
    before = [ln for ln in kept[:title_index] if ln]
    if before:
        notes.append(f"{len(before)} line(s) above the title were kept in the reflection")
    body_lines = kept[:title_index] + kept[title_index + 1:]
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(body_lines)).strip()
    if not body:
        raise FormatError("The reading has a title but no reflection text under it.")
    return title, body, notes
