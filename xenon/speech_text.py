"""Turn a written reply into something that sounds right read aloud.

Both voices (SAPI and Kokoro) read text literally:
* "https://..." comes out letter by letter;
* "**bold**" says "asterisk";
* "e.g." becomes "e g";
* "3-5" becomes "three minus five".

This module fixes those, without changing what the reply says.
"""
from __future__ import annotations

import re

_ABBREVIATIONS = {
    r"\be\.g\.": "for example", r"\bi\.e\.": "that is", r"\betc\.": "and so on",
    r"\bvs\.?": "versus", r"\bapprox\.": "about", r"\bmins?\b": "minutes", r"\bsecs?\b": "seconds",
    r"\bhrs?\b": "hours", r"\bw/o\b": "without", r"\bw/": "with ",
}
# Multi-character symbols first: "=>" must not become "equals >".
_SYMBOLS = {"->": ", then ", "=>": ", then ", "→": ", then ", "&": " and ", "@": " at ", "+": " plus ", "=": " equals ",
            "≈": " about ", "~": " about ", "°C": " degrees Celsius", "°F": " degrees Fahrenheit", "°": " degrees"}
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F900-\U0001F9FF️‍]+")


def for_speech(text: str) -> str:
    if not text:
        return ""
    s = text
    s = re.sub(r"```.*?```", " (code shown on screen) ", s, flags=re.S)
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)                       # images
    s = re.sub(r"\[([^\]]+)\]\((?:https?://)?[^)]*\)", r"\1", s)      # [text](url) -> text
    s = re.sub(r"https?://(?:www\.)?([a-z0-9.-]+)\S*", lambda m: f" a link to {m.group(1)} ", s, flags=re.I)
    s = re.sub(r"(?m)^\s*#{1,6}\s*", "", s)                           # headings
    s = re.sub(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+", "", s)                 # bullets / numbered lists
    s = re.sub(r"(\*\*|__|\*|_)(\S(?:.*?\S)?)\1", r"\2", s)           # emphasis
    s = _EMOJI.sub(" ", s)
    s = re.sub(r"(\d)\s*[-–]\s*(\d)", r"\1 to \2", s)                  # 3-5 -> 3 to 5
    s = re.sub(r"(\d)\s*x\s*(\d)", r"\1 by \2", s)                     # 1920x1080
    s = re.sub(r"(\d)%", r"\1 percent", s)
    s = re.sub(r"\$(\d[\d,]*(?:\.\d+)?)", r"\1 dollars", s)
    s = re.sub(r"₹\s?(\d[\d,]*(?:\.\d+)?)", r"\1 rupees", s)
    for pattern, spoken in _ABBREVIATIONS.items():
        s = re.sub(pattern, spoken, s, flags=re.I)
    for symbol, spoken in _SYMBOLS.items():
        s = s.replace(symbol, spoken)
    s = re.sub(r"[`*_#>|]", " ", s)
    # A line break ends a thought: give it a sentence stop so the voice pauses.
    s = re.sub(r"(?<![.!?:;,])\s*\n+\s*", ". ", s)
    s = re.sub(r"\s+([.,!?;:])", r"\1", s)
    s = re.sub(r"([.!?])(?:\s*[.!?])+", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()
