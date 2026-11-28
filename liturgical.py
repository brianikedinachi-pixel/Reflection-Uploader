"""
liturgical.py - the Roman Catholic liturgical calendar, worked out from the date alone.

No website or API is needed: Easter follows a fixed rule and Advent follows Christmas,
and every other season, Sunday and week number hangs off those two dates. That makes
this offline, free, and correct for any year (A, B or C).

What it gives you
  label(date)               -> "31st Sunday in Ordinary Time (Year A)", "Christ the King", ...
  verdict(file_name, date)  -> (True/False/None, specificity)
                               True  = the name points at this day of the Church's year
                               False = the name points at a DIFFERENT day (e.g. "32nd Sunday")
                               None  = the name says nothing about the Church's calendar

Things that differ between countries (both spellings are always ACCEPTED in file names;
these only decide which one the dashboard label shows). Set them in .env if needed:
  EPIPHANY_ON_SUNDAY=true        (false = always 6 Jan)
  ASCENSION_ON_SUNDAY=true       (false = Thursday, 39 days after Easter)
  CORPUS_CHRISTI_ON_SUNDAY=true  (false = Thursday after Trinity Sunday)

Saints' days: the major solemnities and feasts and a list of common memorials are
included, but not every local or optional memorial. Sundays, seasons and the big days
(which is what file names usually mention) are complete.
"""
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

import config  # noqa: F401  (makes sure .env is loaded before we read the flags below)


def _flag(name, default):
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes")


EPIPHANY_ON_SUNDAY = _flag("EPIPHANY_ON_SUNDAY", True)
ASCENSION_ON_SUNDAY = _flag("ASCENSION_ON_SUNDAY", False)
CORPUS_CHRISTI_ON_SUNDAY = _flag("CORPUS_CHRISTI_ON_SUNDAY", True)

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = ["", "January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]

_UNITS = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh",
          8: "eighth", 9: "ninth", 10: "tenth", 11: "eleventh", 12: "twelfth", 13: "thirteenth",
          14: "fourteenth", 15: "fifteenth", 16: "sixteenth", 17: "seventeenth",
          18: "eighteenth", 19: "nineteenth", 20: "twentieth", 30: "thirtieth"}
_TENS = {2: "twenty", 3: "thirty"}


def ordinal_word(n: int) -> str:
    if n in _UNITS:
        return _UNITS[n]
    tens, unit = divmod(n, 10)
    return f"{_TENS[tens]} {_UNITS[unit]}"


WORD_TO_NUM = {ordinal_word(n): n for n in range(1, 35)}


def ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


# ---------------------------------------------------------------------------
# Key dates
# ---------------------------------------------------------------------------
def easter(year: int) -> date:
    """Gregorian Easter Sunday (the standard computus)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def advent_start(year: int) -> date:
    """First Sunday of Advent: the 4th Sunday before 25 December."""
    christmas = date(year, 12, 25)
    back = (christmas.weekday() + 1) % 7 or 7   # days back to the Sunday before Christmas
    return christmas - timedelta(days=back + 21)


def _next_sunday_after(d: date) -> date:
    return d + timedelta(days=(6 - d.weekday()) % 7 or 7)


def _sundays_between(a: date, b: date) -> int:
    """Number of Sundays in (a, b]."""
    first = _next_sunday_after(a)
    return 0 if first > b else (b - first).days // 7 + 1


def epiphany_sunday(year: int) -> date:
    d = date(year, 1, 2)
    while d.weekday() != 6:
        d += timedelta(days=1)
    return d


def epiphany_date(year: int) -> date:
    return epiphany_sunday(year) if EPIPHANY_ON_SUNDAY else date(year, 1, 6)


def baptism_date(year: int) -> date:
    """Baptism of the Lord. If Epiphany lands on 7 or 8 Jan it is the Monday after."""
    epi = epiphany_date(year)
    if EPIPHANY_ON_SUNDAY and epi.day >= 7:
        return epi + timedelta(days=1)
    return _next_sunday_after(epi)


def sunday_cycle(d: date) -> str:
    """Year A, B or C. The year starts on the first Sunday of Advent."""
    start_year = d.year if d >= advent_start(d.year) else d.year - 1
    return "ABC"[start_year % 3]   # 2025-26 = A, 2026-27 = B, 2027-28 = C


def weekday_cycle(d: date) -> str:
    """Weekday readings in Ordinary Time: Year I (odd calendar years) or II (even)."""
    return "I" if d.year % 2 else "II"


# ---------------------------------------------------------------------------
# Fixed-date celebrations: (month, day, level, label, key, regex for file names)
#   S = solemnity, F = feast, M = memorial (memorials are often optional)
# ---------------------------------------------------------------------------
def _saint(name: str) -> str:
    return rf"\b(?:st|saint)\s+{name}\b"


FIXED = [
    (1, 1, "S", "Mary, Mother of God", "mary-mother-of-god", r"mother of god|solemnity of mary"),
    (1, 21, "M", "St Agnes", "agnes", _saint("agnes")),
    (1, 25, "F", "Conversion of St Paul", "conversion-of-paul", r"conversion of (?:st |saint )?paul"),
    (1, 28, "M", "St Thomas Aquinas", "aquinas", _saint("thomas aquinas")),
    (1, 31, "M", "St John Bosco", "bosco", _saint("john bosco")),
    (2, 2, "F", "Presentation of the Lord", "presentation", r"presentation of the lord|candlemas"),
    (2, 22, "F", "Chair of St Peter", "chair-of-peter", r"chair of (?:st |saint )?peter"),
    (3, 7, "M", "Sts Perpetua and Felicity", "perpetua", r"perpetua"),
    (3, 17, "M", "St Patrick", "patrick", _saint("patrick")),
    (4, 25, "F", "St Mark", "mark", _saint("mark")),
    (4, 29, "M", "St Catherine of Siena", "catherine-of-siena", r"catherine of siena"),
    (5, 1, "M", "St Joseph the Worker", "joseph-worker", r"joseph the worker|joseph worker"),
    (5, 2, "M", "St Athanasius", "athanasius", r"athanasius"),
    (5, 3, "F", "Sts Philip and James", "philip-james", r"philip and james"),
    (5, 14, "F", "St Matthias", "matthias", _saint("matthias")),
    (5, 31, "F", "Visitation of the Blessed Virgin Mary", "visitation", r"visitation"),
    (6, 3, "M", "St Charles Lwanga and companions", "lwanga", r"lwanga|uganda martyrs"),
    (6, 11, "M", "St Barnabas", "barnabas", r"barnabas"),
    (6, 13, "M", "St Anthony of Padua", "anthony", r"anthony of padua"),
    (6, 24, "S", "Nativity of St John the Baptist", "john-baptist-nativity",
     r"nativity of (?:st |saint )?john the baptist|birth of john the baptist"),
    (6, 29, "S", "Sts Peter and Paul", "peter-paul", r"peter and paul"),
    (7, 3, "F", "St Thomas", "thomas-apostle", _saint("thomas(?! aquinas)")),
    (7, 11, "M", "St Benedict", "benedict", r"benedict"),
    (7, 22, "F", "St Mary Magdalene", "mary-magdalene", r"mary magdalene"),
    (7, 25, "F", "St James", "james", _saint("james")),
    (7, 26, "M", "Sts Joachim and Anne", "joachim-anne", r"joachim and anne"),
    (7, 31, "M", "St Ignatius of Loyola", "ignatius", r"ignatius"),
    (8, 6, "F", "Transfiguration of the Lord", "transfiguration", r"transfiguration"),
    (8, 8, "M", "St Dominic", "dominic", _saint("dominic")),
    (8, 10, "F", "St Lawrence", "lawrence", r"lawrence"),
    (8, 15, "S", "Assumption of the Blessed Virgin Mary", "assumption", r"assumption"),
    (8, 22, "M", "Queenship of Mary", "queenship", r"queenship"),
    (8, 24, "F", "St Bartholomew", "bartholomew", r"bartholomew"),
    (8, 27, "M", "St Monica", "monica", r"monica"),
    (8, 28, "M", "St Augustine", "augustine", _saint("augustine")),
    (8, 29, "M", "Passion of St John the Baptist", "john-baptist-passion",
     r"passion of (?:st |saint )?john the baptist|beheading"),
    (9, 8, "F", "Nativity of the Blessed Virgin Mary", "nativity-of-mary",
     r"nativity of (?:the )?(?:blessed )?(?:virgin )?mary"),
    (9, 14, "F", "Exaltation of the Holy Cross", "holy-cross", r"holy cross|triumph of the cross"),
    (9, 15, "M", "Our Lady of Sorrows", "our-lady-of-sorrows", r"our lady of sorrows|sorrowful mother"),
    (9, 21, "F", "St Matthew", "matthew", _saint("matthew")),
    (9, 29, "F", "Sts Michael, Gabriel and Raphael", "archangels", r"archangels?|michael gabriel and raphael"),
    (10, 1, "M", "St Therese of the Child Jesus", "therese", r"therese|theresa of lisieux|little flower"),
    (10, 4, "M", "St Francis of Assisi", "francis-of-assisi", r"francis of assisi"),
    (10, 7, "M", "Our Lady of the Rosary", "rosary", r"our lady of the rosary"),
    (10, 15, "M", "St Teresa of Avila", "teresa-of-avila", r"teresa of avila"),
    (10, 18, "F", "St Luke", "luke", _saint("luke")),
    (10, 28, "F", "Sts Simon and Jude", "simon-jude", r"simon and jude"),
    (11, 1, "S", "All Saints", "all-saints", r"all saints"),
    (11, 2, "S", "All Souls (the Commemoration of All the Faithful Departed)", "all-souls",
     r"all souls|faithful departed"),
    (11, 9, "F", "Dedication of the Lateran Basilica", "lateran", r"lateran"),
    (11, 11, "M", "St Martin of Tours", "martin", r"martin of tours"),
    (11, 22, "M", "St Cecilia", "cecilia", r"cecilia"),
    (11, 30, "F", "St Andrew", "andrew", _saint("andrew")),
    (12, 3, "M", "St Francis Xavier", "francis-xavier", r"francis xavier"),
    (12, 6, "M", "St Nicholas", "nicholas", _saint("nicholas")),
    (12, 7, "M", "St Ambrose", "ambrose", r"ambrose"),
    (12, 12, "M", "Our Lady of Guadalupe", "guadalupe", r"guadalupe"),
    (12, 13, "M", "St Lucy", "lucy", _saint("lucy")),
    (12, 14, "M", "St John of the Cross", "john-of-the-cross", r"john of the cross"),
    (12, 26, "F", "St Stephen, the first martyr", "stephen", _saint("stephen")),
    (12, 27, "F", "St John, Apostle and Evangelist", "john-evangelist", r"john the (?:apostle|evangelist)"),
    (12, 28, "F", "The Holy Innocents", "holy-innocents", r"holy innocents|innocents"),
]

# Celebrations whose date moves, and the big days of the year.
# key -> (regex for file names, strong?)  "strong" keys can prove a name is for a DIFFERENT day.
MOVABLE_PATTERNS = {
    "christ-the-king": (r"christ the king|king of the universe", True),
    "trinity": (r"trinity", True),
    "corpus-christi": (r"corpus christi|body and blood", True),
    "sacred-heart": (r"sacred heart", True),
    "immaculate-heart": (r"immaculate heart", False),
    "mother-of-the-church": (r"mother of the church", False),
    "pentecost": (r"pentecost", True),
    "ascension": (r"ascension", True),
    "ash-wednesday": (r"ash wednesday", True),
    "palm-sunday": (r"palm sunday|passion sunday|sunday of the passion", True),
    "holy-week": (r"holy week", True),
    "holy-thursday": (r"holy thursday|maundy thursday|lord s supper|chrism mass", True),
    "good-friday": (r"good friday|friday of the passion|lord s passion", True),
    "holy-saturday": (r"holy saturday", True),
    "easter-vigil": (r"easter vigil|paschal vigil|vigil of easter", True),
    "triduum": (r"triduum", True),
    "easter-sunday": (r"easter sunday|easter day|resurrection of the lord", True),
    "easter-octave": (r"octave of easter|easter octave", True),
    "divine-mercy": (r"divine mercy", True),
    "epiphany": (r"epiphany(?! (?:week|weekday))", True),
    "after-epiphany": (r"after (?:the )?epiphany", False),
    "baptism": (r"baptism of (?:the|our) lord", True),
    "holy-family": (r"holy family", True),
    "christmas": (r"(?<!after )(?<!before )christmas(?! (?:eve|vigil|octave|season|weekday|week))|nativity of the lord", False),
    "christmas-vigil": (r"christmas eve|christmas vigil|vigil of christmas", False),
    "christmas-octave": (r"christmas octave|octave of christmas|christmas weekday|after christmas|before epiphany", False),
    "immaculate-conception": (r"immaculate conception", True),
    "annunciation": (r"annunciation", True),
    "joseph": (r"\b(?:st|saint) joseph\b(?! the worker)|solemnity of (?:st |saint )?joseph|joseph spouse", True),
}

# Seasons mentioned in a file name (matches every day of that season).
SEASON_PATTERNS = {
    "advent": r"\badvent\b",
    "lent": r"\blent(?:en)?\b",
    "easter": r"\beaster(?:tide)?\b",
    "christmas": r"\bchristmas(?:tide)?\b",
    "ot": r"\bordinary\b",
}

_FIXED_META = {key: (level, pattern) for (_m, _d, level, _l, key, pattern) in FIXED}


# ---------------------------------------------------------------------------
# What a given day is
# ---------------------------------------------------------------------------
@dataclass
class DayInfo:
    date: date
    label: str
    season: str
    strong: set = field(default_factory=set)
    weak: set = field(default_factory=set)


def _overlay(y, e, pent, adv):
    """Celebrations that sit on top of the season: date -> [(level, label, key, strong)]."""
    out = {}

    def add(d, level, label, key, strong=None):
        if strong is None:
            strong = key in MOVABLE_PATTERNS and MOVABLE_PATTERNS[key][1] or (
                key in _FIXED_META and _FIXED_META[key][0] == "S")
        out.setdefault(d, []).append((level, label, key, bool(strong)))

    for (m, dd, level, label, key, _pat) in FIXED:
        d = date(y, m, dd)
        if key == "john-baptist-nativity" and d == pent + timedelta(days=19):
            d = date(y, 6, 23)  # yields to the Sacred Heart
        add(d, level, label, key)

    # St Joseph, 19 March: never on a Sunday of Lent or in Holy Week.
    joseph = date(y, 3, 19)
    if e - timedelta(days=7) <= joseph <= e:
        joseph = e - timedelta(days=8)
    elif joseph.weekday() == 6:
        joseph = date(y, 3, 20)
    add(joseph, "S", "St Joseph, Spouse of the Blessed Virgin Mary", "joseph")

    # Annunciation, 25 March: moves out of Holy Week and the Easter octave, and off Sundays of Lent.
    ann = date(y, 3, 25)
    if e - timedelta(days=7) <= ann <= e + timedelta(days=7):
        ann = e + timedelta(days=8)
    elif ann.weekday() == 6:
        ann = date(y, 3, 26)
    add(ann, "S", "The Annunciation of the Lord", "annunciation")

    # Immaculate Conception, 8 December: moves to Monday when it falls on a Sunday.
    ic = date(y, 12, 8)
    if ic.weekday() == 6:
        ic += timedelta(days=1)
    add(ic, "S", "The Immaculate Conception of the Blessed Virgin Mary", "immaculate-conception")

    # Movable feasts. Both spellings of Epiphany, Ascension and Corpus Christi carry the tag,
    # so a file named for either date is recognised; the label follows the flags above.
    epi_sun, epi_jan6 = epiphany_sunday(y), date(y, 1, 6)
    add(epi_sun, "S" if EPIPHANY_ON_SUNDAY else "T", "The Epiphany of the Lord", "epiphany")
    add(epi_jan6, "T" if EPIPHANY_ON_SUNDAY else "S", "The Epiphany of the Lord", "epiphany")
    add(baptism_date(y), "S", "The Baptism of the Lord", "baptism")

    asc_thu, asc_sun = e + timedelta(days=39), e + timedelta(days=42)
    add(asc_sun, "S" if ASCENSION_ON_SUNDAY else "T", "The Ascension of the Lord", "ascension")
    add(asc_thu, "T" if ASCENSION_ON_SUNDAY else "S", "The Ascension of the Lord", "ascension")
    add(pent, "S", "Pentecost Sunday", "pentecost")
    add(pent - timedelta(days=1), "T", "Pentecost Vigil", "pentecost")
    add(pent + timedelta(days=1), "M", "Blessed Virgin Mary, Mother of the Church", "mother-of-the-church")
    add(pent + timedelta(days=7), "S", "The Most Holy Trinity", "trinity")
    cc_thu, cc_sun = pent + timedelta(days=11), pent + timedelta(days=14)
    add(cc_sun, "S" if CORPUS_CHRISTI_ON_SUNDAY else "T", "The Most Holy Body and Blood of Christ (Corpus Christi)", "corpus-christi")
    add(cc_thu, "T" if CORPUS_CHRISTI_ON_SUNDAY else "S", "The Most Holy Body and Blood of Christ (Corpus Christi)", "corpus-christi")
    add(pent + timedelta(days=19), "S", "The Most Sacred Heart of Jesus", "sacred-heart")
    add(pent + timedelta(days=20), "M", "Immaculate Heart of Mary", "immaculate-heart")
    add(adv - timedelta(days=7), "S", "Our Lord Jesus Christ, King of the Universe (Christ the King)", "christ-the-king")

    # Christmas
    add(date(y, 12, 25), "S", "Christmas Day, the Nativity of the Lord", "christmas", False)
    add(date(y, 12, 24), "T", "Christmas Eve", "christmas-vigil")
    dec25 = date(y, 12, 25)
    if dec25.weekday() == 6:
        holy_family = date(y, 12, 30)
    else:
        holy_family = dec25 + timedelta(days=(6 - dec25.weekday()))
    add(holy_family, "S", "The Holy Family of Jesus, Mary and Joseph", "holy-family")
    return out


_DISPLACING_FEASTS = {"presentation", "transfiguration", "holy-cross", "lateran"}  # feasts of the Lord beat OT Sundays


def day_info(d: date) -> DayInfo:
    y = d.year
    e = easter(y)
    ash = e - timedelta(days=46)
    pent = e + timedelta(days=49)
    adv = advent_start(y)
    bapt = baptism_date(y)
    sunday = d.weekday() == 6
    dayname = WEEKDAYS[d.weekday()]

    strong, weak = set(), set()
    locked = False  # True when nothing may replace the base label (Triduum, Easter octave, Sundays of Advent/Lent/Easter...)

    def sun(season, n):
        strong.update({f"sun:{season}:{n}", f"sun:any:{n}"})

    def week(season, n):
        strong.update({f"week:{season}:{n}", f"week:any:{n}"})

    if d >= adv and d < date(y, 12, 25):
        season = "advent"
        strong.add("season:advent")
        n = (d - adv).days // 7 + 1
        if sunday:
            label = f"{ordinal_word(n).title()} Sunday of Advent"
            sun("advent", n)
            locked = True
        else:
            label = f"{dayname} of the {ordinal(n)} week of Advent"
            week("advent", n)

    elif d >= date(y, 12, 25) or d <= bapt:
        season = "christmas"
        strong.add("season:christmas")
        epi = epiphany_date(y) if d.month == 1 else None
        if d == date(y, 12, 25):
            label, locked = "Christmas Day, the Nativity of the Lord", True
        elif d.month == 12:
            label = f"{dayname} within the Octave of Christmas"
            weak.add("christmas-octave")
        elif d.month == 1 and d.day == 1:
            label = "Mary, Mother of God"
            weak.add("christmas-octave")
        elif sunday and 2 <= d.day <= 5 and not EPIPHANY_ON_SUNDAY:
            label = "Second Sunday after Christmas"
            sun("christmas", 2)
        elif epi and d > epi:
            label = f"{dayname} after Epiphany"
            weak.add("after-epiphany")
        else:
            label = f"{dayname} of the Christmas season ({d.day} {MONTHS[d.month]})"
            weak.add("christmas-octave")

    elif d < ash:
        season = "ot"
        strong.add("season:ot")
        n = 1 + _sundays_between(bapt, d)
        if sunday:
            label = f"{ordinal(n)} Sunday in Ordinary Time"
            sun("ot", n)
        else:
            label = f"{dayname} of the {ordinal(n)} week in Ordinary Time"
            week("ot", n)

    elif d < e:
        season = "lent"
        strong.add("season:lent")
        if d == ash:
            label, locked = "Ash Wednesday", True
            strong.add("ash-wednesday")
        elif d < ash + timedelta(days=4):
            label = f"{dayname} after Ash Wednesday"
        else:
            delta = (d - (e - timedelta(days=42))).days
            n = delta // 7 + 1
            if n <= 5:
                if sunday:
                    label = f"{ordinal(n)} Sunday of Lent"
                    sun("lent", n)
                    locked = True
                else:
                    label = f"{dayname} of the {ordinal(n)} week of Lent"
                    week("lent", n)
            else:  # Palm Sunday and Holy Week
                locked = True
                if sunday:
                    label = "Palm Sunday of the Passion of the Lord"
                    strong.add("palm-sunday")
                    sun("lent", 6)
                elif d == e - timedelta(days=3):
                    label = "Holy Thursday (Mass of the Lord's Supper)"
                    strong.update({"holy-thursday", "triduum"})
                elif d == e - timedelta(days=2):
                    label = "Good Friday of the Lord's Passion"
                    strong.update({"good-friday", "triduum"})
                elif d == e - timedelta(days=1):
                    label = "Holy Saturday (Easter Vigil)"
                    strong.update({"holy-saturday", "easter-vigil", "triduum", "season:easter"})
                else:
                    label = f"{dayname} of Holy Week"
                    strong.add("holy-week")

    elif d <= pent:
        season = "easter"
        strong.add("season:easter")
        delta = (d - e).days
        n = delta // 7 + 1
        if delta == 0:
            label, locked = "Easter Sunday of the Resurrection of the Lord", True
            strong.add("easter-sunday")
        elif delta <= 6:
            label, locked = f"{dayname} within the Octave of Easter", True
            strong.add("easter-octave")
        elif delta == 49:
            label, locked = "Pentecost Sunday", True
        elif sunday:
            label, locked = f"{ordinal(n)} Sunday of Easter", True
            sun("easter", n)
            if n == 2:
                label += " (Divine Mercy Sunday)"
                strong.add("divine-mercy")
        else:
            label = f"{dayname} of the {ordinal(n)} week of Easter"
            week("easter", n)

    else:
        season = "ot"
        strong.add("season:ot")
        last_sunday = d - timedelta(days=(d.weekday() + 1) % 7)
        n = 35 - (adv - last_sunday).days // 7   # counted back from Christ the King = 34th Sunday
        if sunday:
            label = f"{ordinal(n)} Sunday in Ordinary Time"
            sun("ot", n)
        else:
            label = f"{dayname} of the {ordinal(n)} week in Ordinary Time"
            week("ot", n)

    # Celebrations on top of the season
    items = _overlay(y, e, pent, adv).get(d, [])
    for (_level, _label, key, is_strong) in items:
        (strong if is_strong else weak).add(key)

    if not locked:
        chosen = None
        for level in ("S", "F"):
            for (lv, lab, key, _s) in items:
                if lv != level:
                    continue
                if level == "F" and sunday and key not in _DISPLACING_FEASTS:
                    continue
                chosen = chosen or lab
        if chosen:
            label = chosen
        else:
            memorial = next((lab for (lv, lab, _k, _s) in items if lv == "M"), None)
            if memorial and not sunday:
                label += f" - {memorial} (memorial)"
    else:
        extras = [lab for (lv, lab, _k, _s) in items if lv in ("S", "F")]
        if extras and not label.startswith(extras[0]):
            pass  # the season's own day outranks it; the tag above still lets a file named for it match

    # Year A/B/C for Sundays and solemnities, Year I/II for weekdays in Ordinary Time
    if sunday or any(lv == "S" for (lv, _l, _k, _s) in items):
        label += f" (Year {sunday_cycle(d)})"
    elif season == "ot":
        label += f" (Year {weekday_cycle(d)})"

    return DayInfo(d, label, season, strong, weak)


def label(d: date) -> str:
    return day_info(d).label


# ---------------------------------------------------------------------------
# Reading file names
# ---------------------------------------------------------------------------
_WORDS_RE = "|".join(sorted(WORD_TO_NUM, key=len, reverse=True))
_ORD_RE = re.compile(rf"\b(?:(\d{{1,2}})(?:st|nd|rd|th)|({_WORDS_RE}))\s+(sunday|week)\b(.{{0,40}})")
_WEEK_NUM_RE = re.compile(r"\bweek (\d{1,2})\b")
_COMPILED = {k: (re.compile(p), s) for k, (p, s) in MOVABLE_PATTERNS.items()}
_COMPILED_FIXED = {k: (re.compile(p), lv == "S") for k, (lv, p) in _FIXED_META.items()}
_COMPILED_SEASONS = {k: re.compile(p) for k, p in SEASON_PATTERNS.items()}


def normalize(name: str) -> str:
    n = name.lower().replace("\u2019", "'")
    n = re.sub(r"\.(docx?|txt|pdf|rtf|odt|gdoc)$", "", n)
    n = re.sub(r"[_\-\u2013\u2014.,'()\[\]/:;]+", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def name_tags(name: str):
    """Church-calendar clues in a file name -> (strong_tags, weak_tags)."""
    n = normalize(name)
    strong, weak = set(), set()

    for m in _ORD_RE.finditer(n):
        num = int(m.group(1)) if m.group(1) else WORD_TO_NUM[m.group(2)]
        kind = "sun" if m.group(3) == "sunday" else "week"
        season = next((k for k, rx in _COMPILED_SEASONS.items() if rx.search(m.group(4))), "any")
        strong.add(f"{kind}:{season}:{num}")
    for m in _WEEK_NUM_RE.finditer(n):
        strong.add(f"week:any:{int(m.group(1))}")

    for key, rx in _COMPILED_SEASONS.items():
        if rx.search(n):
            strong.add(f"season:{key}")
    for key, (rx, is_strong) in _COMPILED.items():
        if rx.search(n):
            (strong if is_strong else weak).add(key)
    for key, (rx, is_strong) in _COMPILED_FIXED.items():
        if rx.search(n):
            (strong if is_strong else weak).add(key)
    return strong, weak


def verdict(file_name: str, d: date):
    """
    (True/False/None, specificity)
      True  - the name matches something about this day in the Church's year
      False - the name names a specific Church day, but a different one
      None  - the name has no church-calendar clue
    specificity counts matches that are more than a whole season, so
    '31st Sunday' beats a bare 'Ordinary Time'.
    """
    name_strong, name_weak = name_tags(file_name)
    if not name_strong and not name_weak:
        return None, 0
    info = day_info(d)
    hits = (name_strong | name_weak) & (info.strong | info.weak)
    if hits:
        return True, len([h for h in hits if not h.startswith("season:")])
    if name_strong:
        return False, 0
    return None, 0


if __name__ == "__main__":
    import sys
    days = [date.fromisoformat(a) for a in sys.argv[1:]] or [date.today() + timedelta(days=i) for i in range(3)]
    for day in days:
        print(f"{day:%a %d %b %Y}: {label(day)}")
