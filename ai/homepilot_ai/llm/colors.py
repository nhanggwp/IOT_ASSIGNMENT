"""Vietnamese colour names to RGB.

Needed because the LLM is asked to emit a colour *name* or a hex string, and
Vietnamese colour words do not map one-to-one onto English ones. The important
case is **"xanh"**, which covers both blue and green: "xanh dương"/"xanh nước
biển" is blue, "xanh lá" is green, and bare "xanh" is ambiguous. The system
prompt tells the model to disambiguate, and this table resolves bare "xanh" to
blue, which is what a speaker asking for "đèn xanh" on an RGB lamp almost
always means.

Resolution order is longest-match-first so "xanh lá" is not swallowed by "xanh".
"""

from __future__ import annotations

import re
import unicodedata

from homepilot_contracts import RGB

NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    # --- blues ---
    "xanh duong": (0, 0, 255),
    "xanh nuoc bien": (0, 0, 255),
    "xanh bien": (0, 90, 255),
    "xanh lam": (0, 0, 255),
    "xanh da troi": (120, 190, 255),
    "blue": (0, 0, 255),
    # --- greens ---
    "xanh la": (0, 255, 0),
    "xanh la cay": (0, 255, 0),
    "xanh luc": (0, 255, 0),
    "green": (0, 255, 0),
    # --- bare "xanh": ambiguous, resolved to blue (see module docstring) ---
    "xanh": (0, 0, 255),
    # --- others ---
    "do": (255, 0, 0),
    "red": (255, 0, 0),
    "vang": (255, 220, 0),
    "yellow": (255, 220, 0),
    "cam": (255, 120, 0),
    "orange": (255, 120, 0),
    "tim": (160, 0, 255),
    "purple": (160, 0, 255),
    "violet": (160, 0, 255),
    "hong": (255, 50, 150),
    "pink": (255, 50, 150),
    "trang": (255, 255, 255),
    "white": (255, 255, 255),
    "am": (255, 170, 90),
    "trang am": (255, 170, 90),
    "warm white": (255, 170, 90),
    "nau": (140, 70, 20),
    "brown": (140, 70, 20),
    "den": (0, 0, 0),
    "black": (0, 0, 0),
}

#: Longest first, so "xanh la" wins over "xanh".
_SORTED_NAMES = sorted(NAMED_COLORS, key=len, reverse=True)

#: Whole-word alternation, longest first. Word boundaries matter: a plain
#: substring search makes "ultraviolet" a shade of purple and "lamp" a warm
#: white, while "mau xanh la cay" still matches "xanh la" because the words
#: are space-separated either way.
_NAME_RE = re.compile(
    r"(?<![0-9a-z])(" + "|".join(re.escape(n) for n in _SORTED_NAMES) + r")(?![0-9a-z])"
)

AMBIGUOUS = {"xanh"}


def strip_accents(text: str) -> str:
    """Fold Vietnamese diacritics so 'xanh dương' matches the ASCII table key."""
    text = text.replace("đ", "d").replace("Đ", "D")
    return "".join(
        ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn"
    )


def normalise(text: str) -> str:
    return re.sub(r"\s+", " ", strip_accents(text).lower()).strip()


def parse_color(value: str | dict | None) -> RGB | None:
    """Resolve a colour given as a hex string, a Vietnamese/English name, or a dict."""
    if value is None:
        return None
    if isinstance(value, dict):
        try:
            return RGB.model_validate(value)
        except Exception:
            return None

    text = str(value).strip()
    if not text:
        return None
    if text.startswith("#") or re.fullmatch(r"[0-9a-fA-F]{3}|[0-9a-fA-F]{6}", text):
        try:
            return RGB.from_hex(text)
        except ValueError:
            return None

    key = normalise(text)
    if key in NAMED_COLORS:
        r, g, b = NAMED_COLORS[key]
        return RGB(r=r, g=g, b=b)
    match = _NAME_RE.search(key)
    if match:
        r, g, b = NAMED_COLORS[match.group(1)]
        return RGB(r=r, g=g, b=b)
    return None


def is_ambiguous(value: str | None) -> bool:
    """True when the colour word could mean more than one thing (bare 'xanh')."""
    return bool(value) and normalise(str(value)) in AMBIGUOUS


def describe(rgb: RGB) -> str:
    """Nearest Vietnamese colour name, for echoing a change back to the user."""
    best, best_d = "tùy chỉnh", float("inf")
    for name, (r, g, b) in NAMED_COLORS.items():
        d = (rgb.r - r) ** 2 + (rgb.g - g) ** 2 + (rgb.b - b) ** 2
        if d < best_d:
            best, best_d = name, d
    return best
