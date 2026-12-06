"""The words Xenon should expect to hear, as a Whisper initial prompt.

Whisper spells names it has been shown. Written as short commands rather than
a comma list, the prompt cut word errors on the speech benchmark
(`xenon verify --stt-bench`) from 7.3% to 3.2% on clean audio and from 12.6%
to 7.6% in noise, with no false text on silence. A bare list makes it echo the
list back on short clips.

Sources, all local:
* the wake word;
* the apps Xenon drives;
* names in ``%APPDATA%\\xenon\\contacts.json``;
* the artists you play most (music history);
* ``%APPDATA%\\xenon\\vocabulary.txt``, one word or name per line, for
  anything else (a friend's name, a project, a place).

``XENON_WHISPER_PROMPT`` replaces the whole thing.
"""
from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path

APPS = ("Spotify", "WhatsApp", "YouTube", "Chrome", "Claude", "Gmail", "Notion")
# Whisper's prompt window is 224 tokens; past ~70 words the hint starts to
# leak into short transcripts, so extras are capped.
MAX_EXTRA_TERMS = 24


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA") or Path.home()) / "xenon"


def user_terms(path: Path | None = None) -> list[str]:
    path = path or _appdata() / "vocabulary.txt"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


def contact_names(path: Path | None = None) -> list[str]:
    path = path or _appdata() / "contacts.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [str(name).strip().title() for name in data if str(name).strip()] if isinstance(data, dict) else []


def top_artists(limit: int = 6, history=None) -> list[str]:
    try:
        if history is None:
            from xenon.music_history import MusicHistory

            history = MusicHistory()
        counts = Counter(e.artist.split(",")[0].strip() for e in history.entries() if e.artist.strip())
    except Exception:
        return []
    return [name for name, _ in counts.most_common(limit)]


def build_prompt(wake_word: str = "xenon", contacts: list[str] | None = None, artists: list[str] | None = None,
                 extra: list[str] | None = None) -> str:
    name = (wake_word or "xenon").strip().capitalize()
    contacts = contact_names() if contacts is None else contacts
    artists = top_artists() if artists is None else artists
    extra = user_terms() if extra is None else extra
    sentences = [f"Hey {name}, open Spotify and WhatsApp.", "Ask Claude.", "Check Gmail and Notion."]
    budget = MAX_EXTRA_TERMS
    if artists:
        picked = artists[: min(4, budget)]
        budget -= len(picked)
        sentences.append(f"Play {_join(picked)}.")
    if contacts and budget > 0:
        picked = contacts[: min(6, budget)]
        budget -= len(picked)
        sentences.append(f"Message {_join(picked)}.")
    if extra and budget > 0:
        sentences.append(f"{_join(extra[:budget])}.")
    return " ".join(sentences)


def _join(items: list[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]
