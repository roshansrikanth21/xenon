"""Shared test fixtures: synthetic screens, screenshots and memory sources.

Many tests need "a foreground window with these controls", "a screenshot",
or "an Obsidian vault with these notes". Each test file used to grow its own
copy of those fakes; they live here now so the shapes stay in step with
``xenon.screen`` and new tests can reuse them.

Import with ``from fixtures import ...`` (pytest puts ``tests/`` on sys.path).
Nothing here touches the real desktop, network or the user's data.
"""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

from xenon.screen import CapturedFrame, ScreenContext, UiControl, WindowSnapshot


# ---- screen: UI Automation ------------------------------------------------------------------

def control(role: str, name: str = "", value: str = "", **kw) -> UiControl:
    return UiControl(role=role, name=name, value=value, **kw)


def window(app: str = "Notepad", title: str | None = None, *controls: UiControl) -> WindowSnapshot:
    """A foreground window snapshot. ``window("Notepad", None, control("Edit", "editor", "hi"))``."""
    return WindowSnapshot(app_name=app, title=title if title is not None else f"Untitled - {app}",
                          controls=tuple(controls))


def empty_electron_window(app: str = "Notion", title: str = "Notes - Notion") -> WindowSnapshot:
    """What an Electron or slide-deck window looks like to UIA: chrome only, no text."""
    return window(app, title, control("Document", "Speed Dial"), control("Pane", title), control("Group", "Browser client"))


class FakeUiAutomation:
    def __init__(self, snapshot: WindowSnapshot) -> None:
        self.snapshot = snapshot
        self.calls = 0

    def foreground_window(self) -> WindowSnapshot:
        self.calls += 1
        return self.snapshot


# ---- screen: screenshots and vision ---------------------------------------------------------

def png_bytes(width: int = 2, height: int = 2, rgb: tuple[int, int, int] = (0, 0, 0)) -> bytes:
    """A real, tiny PNG (so code that sniffs or decodes images gets valid bytes)."""
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def frame(width: int = 2, height: int = 2) -> CapturedFrame:
    return CapturedFrame(image=png_bytes(width, height), width=width, height=height)


class FakeCapture:
    def __init__(self, captured: CapturedFrame | None = None) -> None:
        self.frame = captured or frame()
        self.calls = 0

    def capture_foreground(self) -> CapturedFrame:
        self.calls += 1
        return self.frame


class FakeVision:
    def __init__(self, response: str = "vision context") -> None:
        self.response = response
        self.calls = 0
        self.frames: list[CapturedFrame | None] = []

    def describe(self, captured: CapturedFrame | None, snapshot: WindowSnapshot) -> str:
        self.calls += 1
        self.frames.append(captured)
        return self.response


class FailingVision:
    def describe(self, captured: CapturedFrame | None, snapshot: WindowSnapshot) -> str:
        raise RuntimeError("model offline")


class FakeObserver:
    """A ScreenObserver stand-in that returns a fixed context and counts calls."""

    def __init__(self, context: ScreenContext | None = None) -> None:
        self.context = context or ScreenContext("Notepad", "notes.txt - Notepad", "buy milk", False)
        self.calls = 0
        self.prewarmed = 0

    def prewarm(self) -> None:
        self.prewarmed += 1

    def observe(self) -> ScreenContext:
        self.calls += 1
        return self.context


# ---- memory sources -------------------------------------------------------------------------

def obsidian_vault(root: Path, notes: dict[str, str]) -> Path:
    """Write ``{"folder/note.md": "text"}`` under ``root`` and return it."""
    root = Path(root)
    for rel, text in notes.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root
