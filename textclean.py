"""Tidies a reading before it is shown or posted: no emojis, clean spacing, clear paragraphs.
It never rewords anything: only symbols and whitespace are touched."""
import re

# Plain cross and liturgical symbols are text, not emojis, and readings may use them.
_KEEP = {0x2626, 0x2627, 0x2628, 0x2629, 0x2670, 0x2671, 0x271D, 0x271E, 0x271F, 0x2720}
_KEEP |= set(range(0x2669, 0x2670))  # musical notes, flat and sharp signs


def _is_emoji_part(cp: int) -> bool:
    if cp in _KEEP:
        return False
    return (
        0x1F000 <= cp <= 0x1FAFF          # pictographs, faces, hands, flags, transport, symbols
        or 0x2600 <= cp <= 0x27BF         # misc symbols and dingbats (hearts, stars, check marks...)
        or cp in (0x2B50, 0x2B55)         # star, circle
        or 0x231A <= cp <= 0x231B
        or 0x23E9 <= cp <= 0x23F3
        or 0x23F8 <= cp <= 0x23FA
        or cp in (0xFE0E, 0xFE0F, 0x20E3, 0x200D)   # emoji selectors, keycap, joiner
        or 0xE0020 <= cp <= 0xE007F       # tag characters used in some flags
    )


def strip_emojis(text: str) -> str:
    return "".join(ch for ch in text if not _is_emoji_part(ord(ch)))


def clean_text(text: str, reflow: bool = True) -> str:
    """
    - removes emojis
    - turns odd spaces into normal ones and drops invisible characters
    - trims each line and collapses repeated spaces
    - leaves at most one blank line between paragraphs
    - reflow=True: if the text has no blank lines at all, every line becomes its own paragraph
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = strip_emojis(text)
    text = text.replace("\u2028", "\n").replace("\u2029", "\n\n")
    text = text.replace("\u00a0", " ").replace("\u202f", " ").replace("\u2007", " ")
    text = text.replace("\u200b", "").replace("\u2060", "").replace("\ufeff", "")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if reflow and "\n" in text and "\n\n" not in text:
        text = text.replace("\n", "\n\n")
    return text
