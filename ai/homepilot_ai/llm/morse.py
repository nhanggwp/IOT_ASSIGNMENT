"""International Morse code, and plain-ASCII text for a character LCD.

Vietnamese text is reduced to ASCII first (``thằng`` -> ``thang``): Morse has no
codes for diacritics, and an HD44780 character LCD cannot draw them either.
"""

from __future__ import annotations

import unicodedata

MORSE: dict[str, str] = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.",
    "G": "--.", "H": "....", "I": "..", "J": ".---", "K": "-.-", "L": ".-..",
    "M": "--", "N": "-.", "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.",
    "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..",
    "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
    "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.",
    ".": ".-.-.-", ",": "--..--", "?": "..--..", "!": "-.-.--", "/": "-..-.",
    "-": "-....-", "@": ".--.-.", "=": "-...-", "+": ".-.-.",
}


def to_ascii(text: str) -> str:
    """Strip Vietnamese diacritics: 'Thằng chó' -> 'Thang cho'.

    NFD splits a letter from its tone marks, which are then dropped. 'đ' is a
    separate letter, not d plus a mark, so it is mapped by hand.
    """
    text = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


def encode(text: str) -> list[str]:
    """Text -> one Morse code per character, '/' for a word gap.

    Characters with no Morse code are skipped rather than guessed; the caller
    reports which ones were dropped.
    """
    out: list[str] = []
    for ch in to_ascii(text).upper():
        if ch.isspace():
            if out and out[-1] != "/":
                out.append("/")
        elif ch in MORSE:
            out.append(MORSE[ch])
    while out and out[-1] == "/":
        out.pop()
    return out


def unsupported(text: str) -> list[str]:
    """Characters of ``text`` that encode() will skip."""
    return sorted({c for c in to_ascii(text).upper() if not c.isspace() and c not in MORSE})


def timeline(codes: list[str], unit_s: float) -> list[tuple[bool, float]]:
    """Morse codes -> (light_on, seconds) steps, with standard timing.

    dot = 1 unit on, dash = 3 units on; 1 unit off between symbols of a
    letter, 3 between letters, 7 between words.
    """
    steps: list[tuple[bool, float]] = []
    for i, code in enumerate(codes):
        if code == "/":
            continue
        for j, sym in enumerate(code):
            steps.append((True, unit_s * (1 if sym == "." else 3)))
            if j < len(code) - 1:
                steps.append((False, unit_s))
        if i < len(codes) - 1:
            word_gap = codes[i + 1] == "/"
            steps.append((False, unit_s * (7 if word_gap else 3)))
    return steps
