"""Xenon command line: ``python -m xenon screen`` / ``memory``."""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

from xenon import fastpath, websearch
from xenon.actions import ApprovalPolicy, Risk, TaskRunner
from xenon.assistant import Assistant
from xenon.chat import ChatUnavailable, OpenAICompatibleChat
from xenon.chat import config_from_env as chat_config_from_env
from xenon.exports import ExportFormatError, ingest_export
from xenon.memory import MemoryStore
from xenon.notion import (
    NotionClient,
    NotionConfig,
    NotionUnavailable,
    config_from_env as notion_config_from_env,
    sync_to_memory,
)
from xenon.planner import ModelPlanner, PlannerError
from xenon.screen import ScreenObserver
from xenon.skills import SkillError, SkillRegistry
from xenon.vision import OpenAICompatibleVision, VisionUnavailable, config_from_env

DEFAULT_DB_PATH = "memory/xenon.db"


def is_windows() -> bool:
    """Platform guard, separate from ``sys`` so tests can patch just this.

    Patching ``sys.platform`` globally would make stdlib modules such as ``ssl``
    take a Windows code path on Linux, which is a real bug, not a test detail.
    """
    return sys.platform == "win32"


class UnconfiguredVision:
    """Vision provider that explains how to enable the fallback."""

    def describe(self, frame, snapshot) -> str:
        raise VisionUnavailable(
            "local OCR is disabled and no vision model is configured; set "
            "XENON_OCR=1, or set XENON_VISION_API_KEY and XENON_VISION_MODEL"
        )


def _vision_provider():
    """Build the fallback chain: local OCR first, then a configured model."""
    from xenon.ocr import VisionChain, WindowsOcr, local_ocr_enabled

    providers: list[object] = []
    if local_ocr_enabled():
        providers.append(WindowsOcr())
    config = config_from_env()
    if config is not None:
        providers.append(OpenAICompatibleVision(config))
    if not providers:
        return UnconfiguredVision()
    return VisionChain(providers)


def _observer():
    """Build the observer and pay the COM warm-up now, not on the first request."""
    from xenon.windows import WindowsUiAutomation

    automation = WindowsUiAutomation()
    observer = ScreenObserver(automation, _vision_provider(), capture=automation)
    observer.prewarm()
    return observer


def _doctor(args: argparse.Namespace) -> int:
    from xenon.doctor import exit_code, run_checks

    observe = None
    if is_windows():
        observe = lambda: _observer().observe()

    checks = run_checks(
        observe,
        chat_config_from_env(),
        os.environ.get("XENON_DB_PATH", DEFAULT_DB_PATH),
        _skills_root(),
    )
    for check in checks:
        print(f"{check.status.upper():4}  {check.name:18} {check.detail}")
    failed = sum(1 for check in checks if check.status == "fail")
    warned = sum(1 for check in checks if check.status == "warn")
    print(f"\n{len(checks) - failed - warned} ok, {warned} warning(s), {failed} failure(s)")
    return exit_code(checks)


def _screen(args: argparse.Namespace) -> int:
    if not is_windows():
        print("xenon screen requires Windows", file=sys.stderr)
        return 2
    context = _observer().observe()
    print(f"app: {context.app_name}")
    print(f"title: {context.title}")
    print(f"source: {'screenshot' if context.used_vision else 'ui-automation'}"
          + (" (limited)" if context.error else ""))
    if context.error:
        print(f"warning: {context.error}")
    if context.text:
        print("--- context ---")
        print(context.text)
    return 0


def _ask(args: argparse.Namespace) -> int:
    if not is_windows():
        print("xenon ask requires Windows for screen context", file=sys.stderr)
        return 2

    question = _without_wake(" ".join(args.question))
    config = chat_config_from_env()
    if config is None:
        print(
            "no model configured; export GROQ_API_KEY or GEMINI_API_KEY (or set XENON_MODEL_PROVIDER=ollama) to enable answers. See `python -m xenon providers`.",
            file=sys.stderr,
        )
        return 2

    skill = None
    if args.skill:
        try:
            skill = SkillRegistry(_skills_root()).load(args.skill)
        except SkillError as error:
            print(f"skill error: {error}", file=sys.stderr)
            return 2

    with MemoryStore(os.environ.get("XENON_DB_PATH", DEFAULT_DB_PATH)) as store:
        assistant = Assistant(_observer(), store, OpenAICompatibleChat(config))
        try:
            answer = assistant.ask(question, skill=skill)
        except (ChatUnavailable, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

    print(answer.text)
    if answer.memories:
        print("\nsources:")
        for memory in answer.memories:
            print(f"- {memory.title} ({memory.source_kind}: {memory.path})")
    source = "screenshot" if answer.used_vision else "ui-automation"
    if answer.screen_error:
        source += " (limited)"
    print(f"\n[{answer.latency_ms:.0f} ms, screen via {source}]")
    return 0


def _ui(args: argparse.Namespace) -> int:
    if not is_windows():
        print("xenon ui requires Windows", file=sys.stderr)
        return 2

    config = chat_config_from_env()
    if config is None:
        print(
            "no model configured; export GROQ_API_KEY or GEMINI_API_KEY (or set XENON_MODEL_PROVIDER=ollama) to use the command box. See `python -m xenon providers`.",
            file=sys.stderr,
        )
        return 2

    from xenon.ui import CommandBox

    store = MemoryStore(os.environ.get("XENON_DB_PATH", DEFAULT_DB_PATH))
    assistant = Assistant(_observer(), store, OpenAICompatibleChat(config))

    def ask(question: str) -> str:
        answer = assistant.ask(question)
        text = answer.text
        if answer.memories:
            text += "\n\nsources:\n" + "\n".join(
                f"- {memory.title} ({memory.source_kind}: {memory.path})"
                for memory in answer.memories
            )
        return text

    try:
        CommandBox(ask, topmost=not args.no_topmost).run()
    finally:
        store.close()
    return 0


def _voice(args: argparse.Namespace) -> int:
    if not is_windows():
        print("xenon voice requires Windows for speech and screen context", file=sys.stderr)
        return 2

    if getattr(args, "list_mics", False):
        try:
            import sounddevice as sd
        except Exception as error:
            print(f"sounddevice unavailable: {error}", file=sys.stderr)
            return 1
        for index, device in enumerate(sd.query_devices()):
            if int(device.get("max_input_channels", 0)) > 0:
                print(f"{index}: {device.get('name')} (inputs={device.get('max_input_channels')})")
        return 0

    if getattr(args, "list_voices", False):
        from xenon import neural_tts
        from xenon.audio import list_voices

        if neural_tts.available():
            speaker = neural_tts.KokoroSpeaker()
            names = sorted(v for v in speaker._kokoro().get_voices() if v[:3] in {"af_", "am_", "bf_", "bm_"})
            print(f"Kokoro (in use, voice {speaker.voice}): " + ", ".join(names))
            print("  pick with XENON_KOKORO_VOICE=<name>; hear one with: xenon voice --say \"hello\" --voice am_michael")
        voices = list_voices()
        print("SAPI: " + (", ".join(voices) if voices else "none") + "  (XENON_TTS_ENGINE=sapi, XENON_TTS_VOICE=<name>)")
        return 0

    if getattr(args, "say", None):
        from xenon.neural_tts import KokoroSpeaker, available, make_speaker
        from xenon.speech_text import for_speech

        speaker = KokoroSpeaker(voice=args.tts_voice) if args.tts_voice and available() else make_speaker()
        speaker.speak(for_speech(args.say))
        if hasattr(speaker, "close"):
            speaker.close()
        return 0

    config = chat_config_from_env()
    if config is None:
        print(
            "no model configured; export GROQ_API_KEY or GEMINI_API_KEY (or set XENON_MODEL_PROVIDER=ollama) to answer by voice. See `python -m xenon providers`.",
            file=sys.stderr,
        )
        return 2

    mic_device = getattr(args, "mic", None)
    if mic_device is None:
        mic_device = os.environ.get("XENON_MIC_DEVICE")
    if mic_device is not None:
        try:
            mic_device = int(mic_device)
        except (TypeError, ValueError):
            pass

    vad_threshold = getattr(args, "threshold", None)
    if vad_threshold is None:
        raw_threshold = os.environ.get("XENON_VAD_THRESHOLD")
        if raw_threshold is not None:
            try:
                vad_threshold = float(raw_threshold)
            except (TypeError, ValueError):
                vad_threshold = None
    if vad_threshold is None:
        vad_threshold = 0.015

    silence_ms = getattr(args, "silence_ms", None)
    if silence_ms is None:
        raw_silence = os.environ.get("XENON_SILENCE_MS")
        if raw_silence is not None:
            try:
                silence_ms = int(raw_silence)
            except (TypeError, ValueError):
                silence_ms = None
    if silence_ms is None:
        silence_ms = 350
    silence_ms = min(max(silence_ms, 120), 2000)

    # Hands-free is the default: the microphone stays open and a sentence is
    # dispatched as soon as it is followed by a short silence. ``--wake`` (or
    # XENON_WAKE_MODE=wake) restores the wake-word requirement.
    always = os.environ.get("XENON_WAKE_MODE", "always").strip().lower() != "wake"
    if getattr(args, "always", False):
        always = True
    if getattr(args, "wake", False):
        always = False
    if os.environ.get("XENON_ALWAYS_LISTEN", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        always = True

    beam_size = 1
    raw_beam = os.environ.get("XENON_WHISPER_BEAM")
    if raw_beam is not None:
        try:
            beam_size = int(raw_beam)
        except (TypeError, ValueError):
            pass

    # Wire voice into the orb UI instead of the separate Tk status window:
    # push the CLI choices into the environment so the orb's voice runner
    # (which reads XENON_*) picks them up, then run the orb as the voice UI.
    if mic_device is not None:
        os.environ["XENON_MIC_DEVICE"] = str(mic_device)
    os.environ["XENON_VAD_THRESHOLD"] = str(vad_threshold)
    os.environ["XENON_SILENCE_MS"] = str(silence_ms)
    os.environ["XENON_WAKE_MODE"] = "always" if always else "wake"
    os.environ["XENON_WHISPER_BEAM"] = str(beam_size)
    args.voice = True
    args.startup = None
    return _orb(args)

_NO_MODEL = (
    "No model configured. Export GROQ_API_KEY or GEMINI_API_KEY (or set "
    "XENON_MODEL_PROVIDER=ollama), then restart the orb."
)
_SCREEN_QUESTION = (
    "Look at what is on my screen and tell me the single most useful thing "
    "I should do next, with the concrete step."
)


class _OrbBackend:
    """Built on the orb's worker thread, so SQLite and COM live there."""

    def __init__(self, config) -> None:
        self._store = MemoryStore(os.environ.get("XENON_DB_PATH", DEFAULT_DB_PATH))
        self._chat = OpenAICompatibleChat(config) if config is not None else None
        self._assistant = (
            Assistant(_observer(), self._store, OpenAICompatibleChat(config), **_context_kwargs())
            if config is not None
            else None
        )
        if config is not None:
            OpenAICompatibleChat(config).warm_up()

    def _answer(self, question: str):
        from xenon.orb import OrbReply

        if self._assistant is None:
            raise ChatUnavailable(_NO_MODEL)
        answer = self._assistant.ask(question)
        _remember_exchange(question, answer.text, "chat", "typed", private=True)
        sources = [
            f"{memory.title} ({memory.source_kind})" for memory in answer.memories
        ]
        via = "screenshot" if answer.used_vision else "UI Automation"
        # Every Assistant answer is built from the screen (and often memory),
        # so the tablet shows "Private" instead of it.
        return OrbReply(
            answer.text, sources, f"{answer.latency_ms / 1000:.1f}s · {via}", private=True
        )

    def ask(self, text: str):
        from xenon.orb import OrbReply

        text = _without_wake(text)
        fast, understood = _smart_reply(text, self._chat)
        if fast is not None:
            _remember_exchange(text, fast, "command", "typed")
            return OrbReply(fast, note=f"did: {understood}" if understood else "fast path")
        return self._answer(text)

    def screen(self):
        return self._answer(_SCREEN_QUESTION)

    def search(self, query: str):
        from xenon.orb import OrbLink

        results = websearch.search(query, limit=5)
        return [OrbLink(r.title, r.url, re.sub(r"\s+", " ", r.snippet).strip()) for r in results]

    def close(self) -> None:
        self._store.close()


# ---------------------------------------------------------------- tasks --
# "do <goal>" from the Ask pill, voice or the CLI hand-off runs here, on the
# orb's TaskManager thread: the existing ModelPlanner plans, every step is
# classified against the live foreground, cards come from the broker, and
# anything OUTWARD is committed by gate.py with the approved token.

# Friendly names Roshan uses -> the process image they run as. Builds the
# task's app allowlist from his own words. Common English words ("code",
# "files") are left out: "type code in notepad" must not allowlist VS Code.
_APP_ALIASES = {
    "notepad": "notepad.exe", "paint": "mspaint.exe", "calculator": "CalculatorApp.exe",
    "calc": "CalculatorApp.exe", "wordpad": "wordpad.exe", "word": "WINWORD.EXE",
    "excel": "EXCEL.EXE", "powerpoint": "POWERPNT.EXE", "explorer": "explorer.exe",
    "vscode": "Code.exe", "spotify": "Spotify.exe",
    "obsidian": "Obsidian.exe", "settings": "SystemSettings.exe", "whatsapp": "WhatsApp.Root.exe",
    "telegram": "Telegram.exe", "discord": "Discord.exe", "teams": "ms-teams.exe",
    "slack": "slack.exe", "signal": "Signal.exe", "outlook": "olk.exe", "chrome": "chrome.exe",
    "edge": "msedge.exe", "firefox": "firefox.exe", "brave": "brave.exe", "opera": "opera.exe",
}
_KEYBOARD_KINDS = frozenset({"type_text", "press_keys"})
# Words that ask for a message to go out even though OUTWARD_PATTERN (which
# reads button names) does not list them: "tell mom on whatsapp hi" is one
# outward intent. Each such action still needs its own card and click; this
# only sets how many cards the task may raise.
_MESSAGE_VERBS = re.compile(
    r"\b(?:tell|message|msg|dm|ping|email|text|say|respond|answer|wish|"
    # ("reply" is already in OUTWARD_PATTERN, so it is not counted twice.)
    # "whatsapp mom that I'm late": a messenger used as the verb.
    r"(?<!\bon )(?<!\bin )(?<!\bto )(?<!\bvia )(?<!\bopen )(?<!\bfrom )(?<!\busing )"
    r"(?:whatsapp|telegram|discord|slack|signal)(?=\s+(?!and\b|app\b|web\b|desktop\b|window\b|"
    r"chats?\b|messages?\b|is\b|on\b|in\b|to\b)[a-z]))\b"
)
# Who typed the goal is who "your words" may mean. An IPC goal comes from
# another program (the CLI, or a local agent acting as a confused deputy),
# so its text is never labelled as his words on a card.
_HIS_WORDS_ORIGINS = frozenset({"typed", "voice", "cli"})
# A transcript is what Whisper heard, which may be the room: labelled
# "heard", never "your words".
_HEARD_ORIGINS = frozenset({"voice"})
IPC_BADGE = "asked from another program"
INVISIBLE_BADGE = "invisible characters removed"


def _allowlist_for(goal: str) -> frozenset:
    """Apps the task may touch without a card: only ones he named.

    Holds both the process image (what the live foreground reports) and the
    name he used (what a plan's open_app / focus_window target says), so
    "open calculator" matches CalculatorApp.exe and the target "calculator".
    """
    words = set(re.findall(r"[a-z0-9]+", goal.lower()))
    allowed: set[str] = set()
    for name, image in _APP_ALIASES.items():
        if name in words:
            allowed.update((image, name))
    return frozenset(allowed)


def _outward_intents(goal: str) -> int:
    """How many sends/commits his words ask for (the per-task outward cap)."""
    from xenon.actions import OUTWARD_PATTERN
    from xenon.untrusted import skeleton

    folded = skeleton(goal)
    return (
        len(OUTWARD_PATTERN.findall(folded))
        + len(_MESSAGE_VERBS.findall(folded))
        + len(re.findall(r"\b(?:enter|return)\b", folded))
    )


def _app_label(ctx) -> str:
    title = (getattr(ctx, "window_title", "") or "").strip()
    if " - " in title:
        return title.rsplit(" - ", 1)[-1].strip()
    image = os.path.basename(getattr(ctx, "process_image", "") or "")
    stem = re.sub(r"(?i)(\.root)?\.exe$", "", image)
    return title or stem or "an unidentified app"


def _step_label(action, app: str = "") -> str:
    kind = action.kind
    where = f" in {app}" if app else ""
    if kind == "type_text":
        return f"Type into {app}" if app else "Type text"
    if kind == "press_keys":
        return f"Press {action.value or action.target}{where}"
    if kind == "click_control":
        return f'Click "{action.target}"{where}'
    if kind == "open_app":
        return f"Open {action.target}"
    if kind == "focus_window":
        return f"Switch to {action.target}"
    if kind == "write_file":
        return f"Write {action.target}"
    return kind.replace("_", " ").capitalize()


class _DeskSteps:
    """Cards, gate and progress around one plan run by ``TaskRunner``.

    ``context`` is the TaskRunner's context_provider (called before each
    step), ``approve`` its risk-aware approver, and ``execute`` the backend
    it calls: OUTWARD/DESTRUCTIVE steps go through gate.py with the token
    the card produced, everything else through the ordinary backend (which
    refuses OUTWARD on its own).
    """

    def __init__(
        self,
        task,
        tools,
        backend,
        task_context,
        goal: str,
        actions,
        undo_s: float = 5.0,
        commit_backend_factory=None,
        origin: str = "typed",
    ) -> None:
        self.task = task
        self.tools = tools
        self.backend = backend
        self.task_context = task_context
        self.goal = goal
        # Who asked: only typed, spoken or CLI goals are "your words" on a card.
        self.origin = (origin or "").strip().lower()
        self.total = len(actions)
        self.step = 0
        self.undo_s = undo_s
        self.last_ctx = None
        self.keyboard_carded = False
        self.cards = 0
        # Builds the permissive backend inside gate.py (tests pass a fake);
        # None means the real WindowsActionBackend.
        self.commit_backend_factory = commit_backend_factory
        self._tokens: dict[int, tuple[object, Risk]] = {}
        # Composer read-backs shown on OUTWARD cards, by step.
        self._readbacks: dict[int, dict] = {}
        # Where a carded LOCAL step was approved (image, title), by step: it
        # only runs there, not in whatever window is in front at click time.
        self._approved_at: dict[int, tuple[str, str]] = {}

    # -- TaskRunner hooks --------------------------------------------------

    def context(self, action):
        self.step += 1
        self.task.progress(
            f"Step {self.step}/{self.total} · {_step_label(action)}", self.step, self.total
        )
        self.last_ctx = None
        self.last_ctx = self._live(action)
        return self.last_ctx

    def _live(self, action):
        reader = getattr(self.backend, "live_context", None)
        if callable(reader):
            return reader(action)
        return self.task_context  # no foreground facts: classified as unidentified

    def approve(self, action, risk) -> bool:
        from xenon.actions import ApprovalRefused, classify, needs_card

        if self.task.cancelled:
            return False
        ctx = self.last_ctx if self.last_ctx is not None else self.task_context
        fresh, reason = classify(action, ctx)
        risk = risk.stricter(fresh)
        if risk is Risk.DENIED:
            raise ApprovalRefused(f"refused: {reason}")
        keyboard_first = action.kind in _KEYBOARD_KINDS and not self.keyboard_carded
        if risk is Risk.LOCAL and not needs_card(risk, reason) and not keyboard_first:
            return True
        readback = None
        if risk in (Risk.OUTWARD, Risk.DESTRUCTIVE) and self._needs_readback(action, ctx):
            readback = self._readback(action)
            refusal = self._readback_refusal(ctx, readback)
            if refusal:
                raise ApprovalRefused(f"refused: {refusal}; nothing was sent")
            self._readbacks[self.step] = readback
        pending = self.pending_for(action, ctx, risk, reason, readback=readback)
        self.cards += 1
        token = self.tools.broker.request(pending, cancel=self.task.cancel)
        if token is None:
            why = ""
            outcome = getattr(self.tools.broker, "outcome", None)
            if callable(outcome):
                try:
                    why = outcome(pending.action_id) or ""
                except Exception:
                    why = ""
            if why.startswith("refused:"):
                # Not his "no": a cap, the kill switch, no card available.
                raise ApprovalRefused(why)
            return False
        if action.kind in _KEYBOARD_KINDS:
            self.keyboard_carded = True  # the keyboard card is once per task
        if risk in (Risk.OUTWARD, Risk.DESTRUCTIVE):
            self._tokens[self.step] = (token, risk)
        else:
            self._approved_at[self.step] = self._place(ctx)
        return True

    # -- what a card is bound to ---------------------------------------------

    @staticmethod
    def _place(ctx) -> tuple[str, str]:
        from xenon import surfaces

        return (
            surfaces.norm_image(getattr(ctx, "process_image", "") or ""),
            (getattr(ctx, "window_title", "") or "").strip(),
        )

    def _place_check(self, approved: tuple[str, str]):
        def check(live) -> str | None:
            if self._place(live) != approved:
                return "the window changed since you approved"
            return None

        return check

    @staticmethod
    def _needs_readback(action, ctx) -> bool:
        """Enter or a click that may send from a messenger or a web page."""
        from xenon.actions import APP_BROWSER, APP_COMMS, APP_UNKNOWN, strict_app_class

        if action.kind not in {"press_keys", "click_control"}:
            return False
        return strict_app_class(ctx) in (APP_COMMS, APP_BROWSER, APP_UNKNOWN)

    def _readback(self, action) -> dict | None:
        """The focused composer's name (the chat) and text, or None."""
        reader = getattr(self.backend, "composer_readback", None)
        if not callable(reader):
            return None
        try:
            readback = reader(action)
        except Exception:
            return None
        return readback if isinstance(readback, dict) else None

    @staticmethod
    def _readback_refusal(ctx, readback) -> str:
        from xenon.actions import APP_COMMS, strict_app_class

        if readback is None or readback.get("text") is None:
            return "could not read back the message box"
        if strict_app_class(ctx) == APP_COMMS and not str(readback.get("chat") or "").strip():
            return "could not read which chat this would go to"
        return ""

    def execute(self, action):
        from xenon import gate
        from xenon.actions import ActionResult

        if self.task.cancelled:
            return ActionResult(False, "stopped")
        entry = self._tokens.pop(self.step, None)
        if entry is None:
            approved = self._approved_at.pop(self.step, None)
            if approved is not None:
                check = self._place_check(approved)
                expect = getattr(self.backend, "expect_context", None)
                if callable(expect):
                    # Checked against the backend's own live read, right
                    # before input is sent.
                    expect(check)
                else:
                    try:
                        changed = check(self._live(action))
                    except Exception:
                        changed = "could not re-read the window"
                    if changed:
                        return ActionResult(False, f"refused: {changed}; nothing was typed")
            return self.backend.execute(action)
        token, risk = entry
        destructive = risk is Risk.DESTRUCTIVE
        # A few seconds to take an approved send back ("Sending to WhatsApp
        # in 4… Undo"). Stop during the countdown also undoes it.
        if not destructive and not self.tools.undo(
            f"Sending to {_app_label(self.last_ctx)}", self.undo_s, self.task.cancel
        ):
            return ActionResult(False, "undone; nothing was sent")
        commit = gate.commit_destroy if destructive else gate.commit_desktop
        read_back = self._readbacks.pop(self.step, None) is not None

        def live_digest(ctx) -> str:
            readback = None
            if read_back:
                readback = self._readback(action)
                if readback is None or readback.get("text") is None:
                    raise RuntimeError("the message box could not be read back")
            return self.digest(action, ctx, readback)

        approved_digest = getattr(token, "digest", "")

        def same_target(ctx) -> str | None:
            # The commit backend's own read, just before input is sent:
            # focus may have moved since the gate's read.
            if live_digest(ctx) != approved_digest:
                return "the target changed since you approved"
            return None

        try:
            return commit(
                token,
                self.tools.broker,
                lambda: live_digest(self._live(action)),
                gate.desktop_executor(
                    action,
                    self.task_context,
                    destructive=destructive,
                    backend_factory=self.commit_backend_factory,
                    context_check=same_target,
                ),
            )
        except gate.CommitRefused as refusal:
            return ActionResult(False, str(refusal))

    # -- cards -------------------------------------------------------------

    def digest(self, action, ctx, readback: dict | None = None) -> str:
        from xenon import surfaces
        from xenon.approvals import canonical_digest

        payload = {
            "kind": action.kind,
            "target": action.target,
            "value": action.value,
            "app": surfaces.norm_image(getattr(ctx, "process_image", "")),
            "title": getattr(ctx, "window_title", ""),
            "element": getattr(ctx, "element_name", ""),
            "role": getattr(ctx, "element_role", ""),
            "url": getattr(ctx, "url", ""),
        }
        if readback is not None:
            # What Enter or Send commits, and to whom: a draft that grew or
            # a different chat after the card changes the digest.
            payload["chat"] = str(readback.get("chat") or "")
            payload["composer"] = str(readback.get("text") or "")
        return canonical_digest("desktop_commit", payload)

    def pending_for(self, action, ctx, risk: Risk, reason: str, readback: dict | None = None):
        import uuid

        from xenon import surfaces
        from xenon.approvals import NOT_IN_REQUEST, Field, PendingAction
        from xenon.untrusted import exact_span, has_invisible

        app = _app_label(ctx)
        image = os.path.basename(getattr(ctx, "process_image", "") or "") or "unknown"

        his_words = self.origin in _HIS_WORDS_ORIGINS
        mine = "heard" if self.origin in _HEARD_ORIGINS else "your words"

        def in_request(text: str) -> bool:
            return bool(text) and exact_span(text, self.goal)

        def source_of(text: str) -> str:
            # The plan's text is the model's unless it is an exact span of
            # what he typed or said; a goal sent over the pipe is never his,
            # and a transcript is only what was heard.
            return mine if his_words and in_request(text) else "drafter"

        fields = [Field("App", f"{app} ({image})", "xenon")]
        fields.append(Field("Action", _step_label(action, app), source_of(action.value or action.target)))
        if action.kind == "type_text":
            fields.append(Field("Text", action.value, source_of(action.value)))
        elif action.kind == "press_keys":
            fields.append(Field("Keys", action.value or action.target, "xenon"))
            # Enter or Space acts on whatever has focus: name it.
            focused = (getattr(ctx, "element_name", "") or "").strip()
            fields.append(Field("Focused", focused or "(could not be read)", "page"))
        elif action.kind == "click_control":
            page = surfaces.is_browser_image(getattr(ctx, "process_image", ""))
            fields.append(Field("Element", action.target, "page" if page else source_of(action.target)))
        elif action.target:
            fields.append(Field("Target", action.target, source_of(action.target)))
        if readback is not None:
            fields.append(Field("Chat", str(readback.get("chat") or "") or "(not shown)", "page"))
            composer = str(readback.get("text") or "")
            fields.append(Field("Sends", composer or "(the message box is empty)", "page"))
        if getattr(ctx, "url", ""):
            fields.append(Field("Domain", surfaces.url_host(ctx.url) or ctx.url, "page"))
        fields.append(Field("Why", reason.removeprefix("card:").strip(), "xenon"))
        badges = []
        if not his_words:
            badges.append(IPC_BADGE)
        if self.task_context.tainted:
            badges.append("plan read your screen")
        if action.kind in {"type_text", "set_text"} and has_invisible(
            (action.value or "").replace("\n", "").replace("\t", "")
        ):
            badges.append(INVISIBLE_BADGE)
        # Key names ("enter") are never in his words; the badge is for text
        # and names the model chose.
        outward_text = action.value if action.kind in {"type_text", "set_text"} else (
            action.target if action.kind == "click_control" else ""
        )
        if risk is Risk.OUTWARD and outward_text and not in_request(outward_text):
            badges.append(NOT_IN_REQUEST)
        kind = {Risk.OUTWARD: "desktop_commit", Risk.DESTRUCTIVE: "desktop_destroy"}.get(risk, f"local_{action.kind}")
        return PendingAction(
            action_id=uuid.uuid4().hex[:16],
            kind=kind,
            risk=risk,
            title=_step_label(action, app),
            fields=tuple(fields),
            digest=self.digest(action, ctx, readback),
            badges=tuple(badges),
            voice_ok=False,  # voice approvals stay off in phase 1
            task_id=getattr(self.task, "task_id", ""),
        )


def _task_summary(outcome, seconds: float) -> str:
    steps = len(outcome.steps)
    count = f"{steps} step{'s' if steps != 1 else ''} · {seconds:.1f}s"
    if outcome.status == "succeeded":
        return f"Done. ({count})"
    if outcome.status == "unverified":
        return f"Done, but I couldn't verify it. ({count} · unverified)"
    if outcome.status == "denied":
        return f"Stopped: {outcome.detail or 'not approved'}. ({count})"
    return f"That didn't work: {outcome.detail or outcome.status}. ({count})"


def _desktop_task(
    goal: str,
    origin: str,
    tools,
    config,
    planner=None,
    backend_factory=None,
    observe=None,
    commit_backend_factory=None,
    agent_check=None,
    sweep=None,
):
    """The body of an orb task: plan ``goal``, then run it through the cards.

    ``origin`` is who asked (typed, voice, ipc); the plan's steps are always
    classified with origin "model", because the model chose their words.
    The keyword arguments replace the planner, the screen read and the
    backends in tests. ``sweep`` runs before planning (the orb passes the
    once-per-process agent-desktop snapshot sweep); None skips it.
    """
    import time as _time

    def run(task) -> str:
        from xenon.actions import ActionContext
        from xenon.tasks import TaskCancelled
        from xenon.untrusted import redact_secrets

        check = agent_check
        if check is None:
            from xenon.killswitch import agent_allowed as check
        allowed, why = check()
        if not allowed:
            return f"I can't do that: {why}."
        if sweep is not None:
            try:
                sweep()
            except Exception:
                pass  # leftover refmaps are a privacy chore, never a task failure
        started = _time.monotonic()
        task.progress("Planning")
        screen = ""
        try:
            context = (observe or (lambda: _observer().observe()))()
            screen = f"{context.title}\n{context.text}"[:4000]
        except Exception:
            screen = ""
        model_planner = planner
        if model_planner is None:
            if config is None:
                return "Planning a task needs a model key (GROQ_API_KEY or GEMINI_API_KEY)."
            model_planner = ModelPlanner(OpenAICompatibleChat(config))
        try:
            plan = model_planner.plan(goal, redact_secrets(screen))
        except (ChatUnavailable, PlannerError) as error:
            return f"I couldn't plan that: {error}"
        task.check()
        if not plan.actions:
            return "I couldn't find any steps for that."
        # The plan saw the screen, so the task is tainted: open/focus stay
        # inside the apps he named, and egress-shaped steps get cards.
        task_context = ActionContext(
            tainted=bool(screen.strip()),
            user_words=goal,
            allowlist=_allowlist_for(goal),
            origin="model",
        )
        if tools.caps is not None:
            tools.caps.start_task(task.task_id, _outward_intents(goal))
        if backend_factory is not None:
            backend = backend_factory(task_context)
        else:
            from xenon.windows_actions import WindowsActionBackend

            backend = WindowsActionBackend(task_context=task_context)
        try:
            undo_s = float(os.environ.get("XENON_UNDO_S", "5"))
        except ValueError:
            undo_s = 5.0
        steps = _DeskSteps(
            task, tools, backend, task_context, goal, plan.actions,
            undo_s=max(0.0, undo_s), commit_backend_factory=commit_backend_factory,
            origin=origin,
        )
        outcome = TaskRunner(
            ApprovalPolicy(), steps, approver=steps.approve, context_provider=steps.context
        ).run(goal, plan.actions)
        if task.cancelled:
            raise TaskCancelled("stopped")
        return _task_summary(outcome, _time.monotonic() - started)

    return run


def _contacts() -> dict[str, str]:
    """Optional nicknames: %APPDATA%\\xenon\\contacts.json {"mom": "name@example.com"}."""
    import json

    path = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "xenon", "contacts.json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return {str(k).strip().lower(): str(v).strip() for k, v in data.items() if v}
    except Exception:
        return {}


def _mail_task(command, goal: str, origin: str, tools, client_factory=None, agent_check=None):
    """Send one email: resolve the address, save a draft, show the card, undo
    window, then gate.commit_email re-reads the draft from Gmail and sends it.

    Nothing is sent without a clicked card; a refused or denied card leaves
    the draft in his Gmail Drafts folder and says so.
    """

    def run(task) -> str:
        import uuid

        from xenon import gate, gmail
        from xenon.approvals import NOT_IN_REQUEST, Field, PendingAction
        from xenon.untrusted import exact_span

        check = agent_check
        if check is None:
            from xenon.killswitch import agent_allowed as check
        allowed, why = check()
        if not allowed:
            return f"I can't do that: {why}."
        task.progress("Preparing the email")
        try:
            client = (client_factory or gmail.GmailClient.from_disk)()
            account = client.account()
        except gmail.NotConnected:
            return gmail.NOT_CONNECTED
        except (gmail.GmailError, OSError) as error:
            return f"Gmail didn't answer: {error}"
        his_words = origin in _HIS_WORDS_ORIGINS
        mine = "heard" if origin in _HEARD_ORIGINS else "your words"

        def source_of(text: str) -> str:
            return mine if his_words and text and exact_span(text, goal) else "drafter"

        who = command.who.strip()
        address, to_source, to_label = "", "xenon", who
        if gmail.EMAIL_RE.match(who):
            address, to_source = who, source_of(who)
        elif _contacts().get(who.lower()):
            address, to_label = _contacts()[who.lower()], f"{who} (contacts.json)"
        else:
            try:
                found = client.recipients_named(who)
            except (gmail.GmailError, OSError) as error:
                return f"Gmail didn't answer: {error}"
            if not found:
                return (f"I couldn't find an address for {who} in your sent mail. "
                        "Say the address, or add the name to %APPDATA%\\xenon\\contacts.json.")
            if len(found) == 1:
                address, to_label = found[0][1], f"{found[0][0]} (from your sent mail)"
            else:
                choices = [addr for _name, addr in found[:4]]
                picked = task.ask(f"Which {who}?", choices=choices)
                if not picked:
                    return "Not sent: no recipient chosen."
                address, to_label = picked, f"{who} (you picked it)"
        subject = command.subject or gmail.default_subject(command.body)
        task.check()
        try:
            draft = client.create_draft(address, subject, command.body)
            stored = client.get_draft(draft.id)
        except (gmail.GmailError, OSError) as error:
            return f"Couldn't save the draft: {error}"
        # What Gmail stored must be what we asked for, or the card would lie.
        if address.lower() not in stored.to.lower() or " ".join(stored.body.split()) != " ".join(command.body.split()):
            return "Gmail stored a different draft than I wrote; nothing was sent (it is in your Drafts)."
        digest = gmail.draft_digest(stored, account)
        fields = [
            Field("From", account, "xenon"),
            Field("To", f"{to_label} <{address}>" if to_label != address else address, to_source),
            Field("Subject", subject, source_of(command.subject) if command.subject else "drafter"),
            Field("Body", command.body, source_of(command.body)),
        ]
        badges = [] if his_words else [IPC_BADGE]
        if not exact_span(command.body, goal):
            badges.append(NOT_IN_REQUEST)
        if tools.caps is not None:
            tools.caps.start_task(task.task_id, 1)
        pending = PendingAction(
            action_id=uuid.uuid4().hex[:16], kind="email_send", risk=Risk.OUTWARD,
            title=f"Email {address}", fields=tuple(fields), digest=digest, badges=tuple(badges),
            voice_ok=False, task_id=getattr(task, "task_id", ""),
        )
        token = tools.broker.request(pending, cancel=task.cancel)
        if token is None:
            why = ""
            try:
                why = tools.broker.outcome(pending.action_id) or ""
            except Exception:
                why = ""
            reason = why.removeprefix("refused:").strip() if why.startswith("refused:") else "not approved"
            return f"Not sent ({reason}). The draft is in your Gmail Drafts."
        try:
            undo_s = max(0.0, float(os.environ.get("XENON_UNDO_S", "5")))
        except ValueError:
            undo_s = 5.0
        if not tools.undo(f"Emailing {address}", undo_s, task.cancel):
            return "Undone; nothing was sent. The draft is in your Gmail Drafts."
        try:
            result = gate.commit_email(
                token, tools.broker,
                lambda: gmail.draft_digest(client.get_draft(draft.id), account),
                gate.email_executor(client, draft.id),
            )
        except gate.CommitRefused as refusal:
            return f"{refusal}. The draft is in your Gmail Drafts."
        return f"Sent to {address}." if result.ok else f"Not sent: {result.detail}"

    return run


def _claude_ask_task(prompt: str, tools, store=None, runner=None, agent_check=None):
    """Hand ``prompt`` to headless Claude; a usage limit parks the job and the
    orb's duet scheduler says "continue" after the reset."""

    def run(task) -> str:
        from xenon import claude_duet

        check = agent_check
        if check is None:
            from xenon.killswitch import agent_allowed as check
        allowed, why = check()
        if not allowed:
            return f"I can't do that: {why}."
        task.progress("Asking Claude")
        _job, message = claude_duet.start(prompt, store=store, runner=runner, cancel=task.cancel)
        return message

    return run


def _claude_resume_task(job_id: str, tools, store=None, runner=None, typer=None, windows=None):
    """Pick a parked Claude job back up after its limit reset.

    Headless: ``claude -p --resume <session> continue``. Claude Desktop: a card
    first, then ``gate.commit_claude_continue`` focuses the window and types.
    """

    def run(task) -> str:
        import uuid

        from xenon import claude_duet, gate
        from xenon.approvals import Field, PendingAction

        jobs = store or claude_duet.JobStore()
        job = jobs.get(job_id)
        if job is None or job.state in {"done", "failed"}:
            return "That Claude job is already finished."
        if job.mode == "headless":
            task.progress("Claude's limit has reset; continuing")
            try:
                message = claude_duet.resume(job, jobs, runner=runner, cancel=task.cancel)
            except claude_duet.ClaudeUnavailable as error:
                job.state, job.result = "waiting", str(error)
                jobs.put(job)
                return f"I can't reach Claude: {error}."
            return f"Claude continued: {message}"

        def find():
            return windows() if windows is not None else claude_duet.find_windows()

        found = find()
        if not found:
            job.state, job.result = "failed", "Claude Desktop was closed when the limit reset"
            jobs.put(job)
            return "Claude's limit has reset, but Claude Desktop isn't open."
        window = found[0]
        digest = claude_duet.desktop_digest(job, window)
        fields = (
            Field("App", f"Claude Desktop: {window.title}", "xenon"),
            Field("Types", "continue, then Enter", "xenon"),
            Field("Claude said", job.limit_line or "usage limit reached", "claude"),
        )
        if tools.caps is not None:
            tools.caps.start_task(task.task_id, 1)
        pending = PendingAction(
            action_id=uuid.uuid4().hex[:16], kind="claude_continue", risk=Risk.OUTWARD,
            title="Claude's limit has reset: type continue?", fields=fields, digest=digest,
            badges=(), voice_ok=False, task_id=getattr(task, "task_id", ""),
        )
        token = tools.broker.request(pending, cancel=task.cancel)
        if token is None:
            job.state, job.result = "failed", "you didn't approve the continue"
            jobs.put(job)
            return "Okay, I won't type into Claude."
        try:
            undo_s = max(0.0, float(os.environ.get("XENON_UNDO_S", "5")))
        except ValueError:
            undo_s = 5.0
        if not tools.undo("Typing continue into Claude", undo_s, task.cancel):
            job.state, job.result = "failed", "undone"
            jobs.put(job)
            return "Undone; nothing was typed."

        def reread() -> str:
            live = [w for w in find() if w.handle == window.handle]
            if not live:
                raise LookupError("the Claude window is gone")
            return claude_duet.desktop_digest(job, live[0])

        try:
            result = gate.commit_claude_continue(
                token, tools.broker, reread,
                gate.claude_desktop_executor(typer or claude_duet.DesktopTyper(), window),
            )
        except gate.CommitRefused as refusal:
            job.state, job.result = "failed", str(refusal)
            jobs.put(job)
            return str(refusal)
        job.state = "done" if result.ok else "failed"
        job.result = result.detail
        jobs.put(job)
        return "Told Claude to continue." if result.ok else f"Couldn't type into Claude: {result.detail}"

    return run


def _start_claude_duet(app):
    """The orb's duet loop: due jobs come back as tasks (so they show in the
    task panel, and a Desktop continue gets its card)."""
    from xenon import claude_duet

    if app.tasks is None or os.environ.get("XENON_CLAUDE_DUET", "").strip().lower() in {"0", "off", "false", "no"}:
        return None
    scheduler = claude_duet.Scheduler(on_due=lambda job: app.tasks.submit(f"claude resume {job.id}", origin="duet"))
    scheduler.start()
    return scheduler


_DUET_RESUME = re.compile(r"^claude resume ([0-9a-f]{8})$")


def _make_orb_task(goal: str, origin: str, tools, config):
    from xenon import claude_duet, gmail

    resume = _DUET_RESUME.match(goal)
    if resume and origin == "duet":
        return _claude_resume_task(resume.group(1), tools)
    prompt = claude_duet.parse_ask(goal)
    if prompt is not None:
        return _claude_ask_task(prompt, tools)
    command = gmail.parse(goal)
    if command is not None and command.kind == "send":
        return _mail_task(command, goal, origin, tools)
    return _desktop_task(goal, origin, tools, config, sweep=_sweep_snapshots_once)


def _orb_task_services(config):
    """What the orb needs to run "do <goal>" tasks (see xenon.orb.OrbTasks)."""
    from xenon.orb import TaskServices

    return TaskServices(
        make_task=lambda goal, origin, tools: _make_orb_task(goal, origin, tools, config),
        is_t0=_recognised,
        clean=_without_wake,
    )


_SWEPT: list[bool] = []


def _sweep_snapshots_once() -> None:
    """Delete stale agent-desktop refmaps (window titles in plain text) once
    per orb process, on the first task's thread rather than at startup, so
    an orb that never runs a task pays nothing."""
    if _SWEPT:
        return
    _SWEPT.append(True)
    from xenon.desktop import sweep_stale_snapshots

    sweep_stale_snapshots()


FOCUS_LISTEN_S = 8.0

# Once the user stops talking, hold other apps down briefly (natural pause
# between words and before Xenon's reply) before restoring their exact levels.
SPEECH_DUCK_TAIL_S = 0.8

# One orb per session; see ``_claim_orb_mutex``.
ORB_MUTEX_NAME = "Local\\XenonOrb"
_ORB_MUTEX = None


def _next_announcement(hooks) -> tuple[str, str] | None:
    """A queued ("say" | "ask", text) from the orb (task results, questions)."""
    say_queue = getattr(hooks, "say", None)
    if say_queue is None:
        return None
    try:
        kind, text = say_queue.get_nowait()
    except Exception:
        return None
    text = str(text or "").strip()
    return (str(kind), text) if text else None


def _focus_utterance(hooks, focus_until: float, now: float) -> bool:
    """Take this utterance without the wake word? Only inside the 8 s after
    a waiting task's question was spoken, and only while it still waits."""
    focus = getattr(hooks, "focus_listen", None)
    if focus is None or getattr(hooks, "task", None) is None or now >= focus_until:
        return False
    try:
        return bool(focus())
    except Exception:
        return False


def _voice_dispatch(command: str, hooks, smart_reply, answer, origin: str = "voice") -> tuple[str, bool]:
    """One woken voice command -> (reply, private).

    Task hand-off first ("do ...", "stop", a waiting task's answer), then
    the instant parsers and router (T0/T1), then the assistant, as today.
    ``origin`` is "voice" when the utterance may start a task (push-to-talk,
    or the wake word started it) and "voice-ambient" otherwise.
    """
    task = getattr(hooks, "task", None)
    if task is not None:
        try:
            routed = task(command, origin)
        except Exception as error:  # a task-layer bug must not kill the voice loop
            routed = f"I couldn't start that: {error}"
        if routed is not None:
            return routed, False
    fast, _understood = smart_reply(command)
    if fast is not None:
        return fast, False
    return answer(command), True


def _exchange(hooks, command: str, reply: str, private: bool) -> None:
    try:
        hooks.exchange(command, reply, private)
    except TypeError:  # an older two-argument hook
        hooks.exchange(command, reply)


def _read_frame_and_level(source) -> tuple[object, float]:
    """Read one mic frame and compute its level exactly once.

    ``MicrophoneSource`` does the RMS in numpy while converting the samples;
    injected fakes only have ``read_frame``, so keep that path working too.
    """
    frame_ms = getattr(source, "frame_ms", None)
    start = time.monotonic() if frame_ms is not None else 0.0
    read_with_level = getattr(source, "read_frame_with_level", None)
    if read_with_level is not None:
        result = read_with_level()
    else:
        frame = source.read_frame()
        if not frame:
            result = (frame, 0.0)
        else:
            import math

            result = (frame, math.sqrt(sum(value * value for value in frame) / len(frame)))
    if frame_ms is not None:
        # A healthy sounddevice read blocks for roughly one frame. If a device
        # hands back data instantly (dropped/broken stream), don't spin at
        # thousands of frames a second and burn a core all day.
        wait = float(frame_ms) / 1000 - (time.monotonic() - start)
        if wait > 0.002:
            time.sleep(wait)
    return result


def _orb_voice_runner(config):
    """Return a runner for the orb's Voice toggle, or None without the extras."""
    import importlib.util

    # Only check that the voice packages exist. Importing faster-whisper here
    # reserved ~512 MB (numpy, its math library, the speech engine) at every
    # startup even with voice off; it now loads when voice is switched on.
    if importlib.util.find_spec("sounddevice") is None or importlib.util.find_spec("faster_whisper") is None:
        return None

    def run(hooks, stop) -> None:
        import math as _math
        import threading
        import time

        from xenon.audio import (
            BargeInDetector,
            MicrophoneSource,
            SapiSpeaker,
            UtteranceDetector,
            WhisperTranscriber,
        )
        from xenon.wake import WakeGate
        from xenon.identity import wake_word as configured_wake_word

        wake_word = configured_wake_word()
        aliases = tuple(
            part.strip()
            for part in os.environ.get("XENON_WAKE_ALIASES", "zenon").split(",")
            if part.strip()
        )
        # The orb floats on screen all day, so it waits for its name by default
        # instead of answering every sentence; XENON_WAKE_MODE=always opts out.
        always = os.environ.get("XENON_WAKE_MODE", "wake").strip().lower() == "always"

        def env_number(name, default, kind):
            try:
                return kind(os.environ.get(name, default))
            except (TypeError, ValueError):
                return default

        # Alexa-style barge-in: if the user starts talking while Xenon is
        # replying, turn Xenon's own voice down, then stop and listen.
        barge_in = os.environ.get("XENON_BARGE_IN", "on").strip().lower() not in {"0", "off", "false", "no"}
        barge_opts = dict(
            ratio=env_number("XENON_BARGE_IN_RATIO", 1.6, float),
            stop_ratio=env_number("XENON_BARGE_IN_STOP_RATIO", 2.4, float),
            need_ms=env_number("XENON_BARGE_IN_MS", 180, int),
        )
        barge_volume = int(max(0, min(100, env_number("XENON_BARGE_IN_VOLUME", 35, int))))

        from xenon import audio_settings

        mic = audio_settings.current_input()
        hooks.state("thinking", "loading speech model")
        from xenon.neural_tts import make_speaker

        speaker = make_speaker()
        source = MicrophoneSource(device=mic)

        def make_detector():
            from xenon.audio import voice_detector

            return voice_detector()

        detector = make_detector()
        transcriber = WhisperTranscriber(
            os.environ.get("XENON_WHISPER_MODEL", "base.en"),
            os.environ.get("XENON_WHISPER_DEVICE", "cpu"),
            os.environ.get("XENON_WHISPER_COMPUTE", "int8"),
            initial_prompt=os.environ.get("XENON_WHISPER_PROMPT") or _speech_prompt(wake_word),
            beam_size=env_number("XENON_WHISPER_BEAM", 1, int),
            language=os.environ.get("XENON_WHISPER_LANGUAGE", "en"),
        )
        # Cold-loading the model on the first word costs a few seconds. Warm it
        # in the background while the orb is already showing "loading voice".
        if os.environ.get("XENON_WHISPER_WARMUP", "on").strip().lower() not in {"0", "off", "false", "no"}:
            def warm():
                for part in (transcriber, speaker):
                    try:
                        if hasattr(part, "warmup"):
                            part.warmup()
                    except Exception:
                        pass
            threading.Thread(target=warm, daemon=True, name="xenon-whisper-warm").start()
        store = MemoryStore(os.environ.get("XENON_DB_PATH", DEFAULT_DB_PATH))
        # Without a model, open/switch/search still work through the fast path.
        assistant = (
            Assistant(
                _observer(), store, OpenAICompatibleChat(config),
                max_memories=2, max_context_chars=1800, **_context_kwargs(),
            )
            if config is not None
            else None
        )
        from xenon import chime
        from xenon.wake import DEFAULT_TTL_S

        gate = WakeGate(wake_word, aliases=aliases, always=always)
        router_model = OpenAICompatibleChat(config) if config is not None else None
        armed_until = 0.0
        last_spoken = {"text": "", "at": 0.0}

        def waiting() -> None:
            """Standby (waiting for the name) or listening (taking a command)."""
            if always:
                hooks.state("listening", "always listening")
            elif time.monotonic() < armed_until:
                hooks.state("listening", "go ahead")
            else:
                hooks.state("standby", f"say “{wake_word}” anywhere in a sentence")

        from xenon.duck import make_ducker

        ducker = make_ducker()
        listen_now = getattr(hooks, "listen_now", None)
        focus_until = 0.0
        speech_end_at = 0.0     # when the user's last utterance finished

        def say(reply: str) -> bool:
            """Speak a reply; True means the user talked over it and won."""
            nonlocal detector
            if not (reply or "").strip():
                return False  # e.g. a wake-less utterance nothing was waiting for
            hooks.state("speaking", reply[:120])
            spoken = _speakable(reply)
            last_spoken["text"] = spoken
            last_spoken["at"] = time.monotonic()
            gate.set_speaking(True)
            interrupted = False
            volume = getattr(speaker, "volume", 100)
            async_ok = all(hasattr(speaker, name) for name in
                           ("speak_async", "stop", "is_speaking", "set_volume"))
            try:
                if barge_in and async_ok:
                    watcher = BargeInDetector(**barge_opts)
                    ducked = False
                    speaker.speak_async(spoken)
                    # Watch the mic while it talks. Stage 1 lowers Xenon's own
                    # volume; stage 2 cuts it off so the user can be heard.
                    while speaker.is_speaking():
                        frame, rms = _read_frame_and_level(source)
                        if frame:
                            hooks.level(min(1.0, rms / 0.08))
                            verdict = watcher.feed(rms)
                            if verdict >= 1 and not ducked:
                                speaker.set_volume(min(volume, barge_volume))
                                ducked = True
                            if verdict >= 2:
                                speaker.stop()
                                interrupted = True
                                break
                    if ducked:
                        speaker.set_volume(volume)
                    if not interrupted:
                        # SAPI returns before the speakers have finished; stay
                        # deaf through the tail so it cannot answer itself.
                        _drain_tail(source)
                else:
                    speaker.speak(spoken)
                    _drain_tail(source)
            finally:
                gate.set_speaking(False)
            # The input stream buffered Xenon's own voice while it spoke;
            # reopening it drops that audio so it cannot answer itself.
            source.close()
            detector = make_detector()
            if interrupted:
                # The user spoke up: show that Xenon is listening again.
                chime.play("wake")
                hooks.state("listening", "go ahead")
            return interrupted

        def answer(command: str) -> str:
            hooks.state("thinking", command)
            try:
                if assistant is None:
                    raise ChatUnavailable(
                        "I can open apps, switch windows and search, but "
                        "answering needs a model key."
                    )
                return assistant.ask(command, brief=True).text
            except ChatUnavailable as error:
                return str(error)

        try:
            waiting()
            shown_armed = False
            while not stop.is_set():
                # Nothing is holding the duck and the user has stopped talking:
                # put every other app back at the exact level it had before.
                if (
                    speech_end_at
                    and ducker.ducked
                    and not shown_armed
                    and time.monotonic() - speech_end_at >= SPEECH_DUCK_TAIL_S
                ):
                    ducker.restore()
                    speech_end_at = 0.0
                announcement = _next_announcement(hooks)
                if announcement is not None:
                    # A task finished or asked something: say it. A question
                    # opens one wake-less listen (8 s) for the answer.
                    kind, spoken = announcement
                    speech_end_at = 0.0   # Xenon is about to speak; hold the duck
                    ducker.duck()
                    say(spoken)
                    ducker.restore()
                    if kind == "ask":
                        focus_until = time.monotonic() + FOCUS_LISTEN_S
                    waiting()
                    continue
                if listen_now is not None and listen_now.is_set():
                    # Push-to-talk: listen now, no wake word, music turned down.
                    listen_now.clear()
                    gate.arm()
                    speech_end_at = 0.0
                    ducker.duck()
                    detector.reset()
                    armed_until = time.monotonic() + DEFAULT_TTL_S
                    shown_armed = True
                    chime.play("wake")
                    waiting()
                frame, rms = _read_frame_and_level(source)
                if frame:
                    hooks.level(min(1.0, rms / 0.08))
                # Drop back to standby once the armed window runs out.
                if shown_armed and time.monotonic() >= armed_until:
                    shown_armed = False
                    speech_end_at = 0.0
                    ducker.restore()
                    waiting()
                # The instant the user starts talking, lower everything else —
                # music, browser, games — and remember the levels to put back.
                if getattr(detector, "speaking", False) and not ducker.ducked:
                    ducker.duck()
                    speech_end_at = 0.0
                pcm = detector.feed(frame, rms)
                if pcm is not None:
                    speech_end_at = time.monotonic()   # last word heard
                if pcm is None:
                    continue
                text = (transcriber.transcribe(pcm, source.sample_rate) or "").strip()
                if not text or stop.is_set():
                    continue
                if (
                    time.monotonic() - last_spoken["at"] < ECHO_WINDOW_S
                    and _is_own_echo(text, last_spoken["text"])
                ):
                    # Xenon heard its own reply (leaky headset, loud speakers,
                    # the tail of its voice). Never answer itself.
                    continue
                command = gate.feed(text)
                if command is None and _focus_utterance(hooks, focus_until, time.monotonic()):
                    # One utterance without the wake word, for the task that
                    # asked. It can answer or pick; it can never approve.
                    focus_until = 0.0
                    chime.play("heard")
                    hooks.state("heard", text)
                    try:
                        reply = hooks.task(text, "voice-focus") or ""
                    except Exception:
                        reply = ""
                    if reply and not stop.is_set():
                        say(reply)
                    waiting()
                    continue
                if command is None:
                    if gate.armed and not shown_armed:
                        # Heard just the name: chime and wait for the command.
                        armed_until = time.monotonic() + DEFAULT_TTL_S
                        shown_armed = True
                        # Like a smart speaker: turn the music down while
                        # listening for the command.
                        ducker.duck()
                        detector.reset()
                        chime.play("wake")
                        waiting()
                    continue
                armed_until = 0.0
                shown_armed = False
                speech_end_at = 0.0     # hold until Xenon's reply is finished
                ducker.duck()  # keep it down while thinking and replying
                chime.play("heard")
                hooks.state("heard", command)
                heard_as = "voice" if gate.may_start_task else "voice-ambient"
                reply, private = _voice_dispatch(
                    command,
                    hooks,
                    lambda text: _smart_reply(text, router_model, origin="voice", control_origin=heard_as),
                    answer,
                    origin=heard_as,
                )
                _exchange(hooks, command, reply, private)
                _remember_exchange(command, reply, "chat" if private else "command", heard_as, private)
                if stop.is_set():
                    break
                say(reply)
                ducker.restore()
                waiting()
        finally:
            ducker.restore()
            source.close()
            store.close()

    return run

def _fields(args: argparse.Namespace) -> int:
    """Watch clicked text fields and offer suggestions from the local profile."""
    if not is_windows():
        print("xenon fields requires Windows", file=sys.stderr)
        return 2
    try:
        from xenon.field_assistant import FieldAssistant
    except ImportError as error:
        print(f"the field assistant needs pywin32 and tkinter: {error}", file=sys.stderr)
        return 2
    assistant = FieldAssistant()
    print("fields: click a text field for suggestions (nothing is filled automatically)", flush=True)
    try:
        assistant.run()
    except KeyboardInterrupt:
        assistant.stop()
    return 0


def _goto(args: argparse.Namespace) -> int:
    from xenon import navigate

    reply = navigate.run(" ".join(args.place))
    print(reply or "I don't know that place. Try: desktop, documents, downloads, pictures, music, videos, home.",
          file=sys.stderr if reply is None else sys.stdout)
    return 0 if reply else 1


def _claude(args: argparse.Namespace) -> int:
    """`xenon claude ...`: the duet from a terminal (headless jobs only; a
    Claude Desktop continue needs the orb's card)."""
    from datetime import datetime

    from xenon import claude_duet

    store = claude_duet.JobStore()
    sub = args.claude_command

    def wait_for(job) -> int:
        while job.state in {"waiting", "resuming"}:
            left = (job.reset_at or (job.updated + claude_duet.UNKNOWN_RESET_RETRY_S)) + claude_duet.RESET_MARGIN_S - time.time()
            if left > 0:
                print(f"waiting {int(left // 60)} min for Claude's limit to reset (Ctrl+C stops; the job stays parked)", flush=True)
                time.sleep(left)
            job.state = "resuming"
            store.put(job)
            print(claude_duet.resume(job, store), flush=True)
            job = store.get(job.id) or job
        return 0 if job.state == "done" else 1

    try:
        if sub == "ask":
            job, message = claude_duet.start(" ".join(args.prompt), cwd=args.cwd or None, store=store)
            print(message, flush=True)
            if job.state == "waiting" and args.wait:
                return wait_for(job)
            return 0 if job.state in {"done", "waiting"} else 1
        if sub == "jobs":
            jobs = store.load()
            if not jobs:
                print("No Claude jobs yet.")
            for job in jobs[-20:]:
                when = claude_duet.describe_reset(job.reset_at) if job.state == "waiting" else ""
                made = datetime.fromtimestamp(job.created).strftime("%d %b %H:%M")
                print(f"{job.id}  {job.mode:8} {job.state:8} {made}  {job.prompt[:50]!r} {when}")
            return 0
        if sub == "resume":
            if args.job:
                job = store.get(args.job)
                if job is None or job.mode != "headless" or job.state in {"done", "failed"}:
                    print("No open headless job with that id (`xenon claude jobs` lists them).", file=sys.stderr)
                    return 2
                due = [job]
            else:
                due = [j for j in store.claim_due() if j.mode == "headless"]
            if not due:
                print("Nothing is due yet.")
            for job in due:
                print(f"{job.id}: {claude_duet.resume(job, store)}", flush=True)
            return 0
        if sub == "wait":
            job = store.get(args.job)
            if job is None or job.mode != "headless":
                print("No headless job with that id (Desktop continues run in the orb).", file=sys.stderr)
                return 2
            return wait_for(job)
        if sub == "watch":
            print("Watching for Claude limits (Ctrl+C stops). Desktop continues need the orb's card.", flush=True)
            scheduler = claude_duet.Scheduler(on_due=lambda job: print(
                f"{job.id}: {claude_duet.resume(job, store)}" if job.mode == "headless" else
                f"{job.id}: Claude Desktop's limit has reset; open the orb to approve typing continue.", flush=True),
                store=store)
            while True:
                scheduler.tick()
                time.sleep(claude_duet.watch_interval_s())
        if sub == "check":
            _job, message = claude_duet.check_desktop(store)
            print(message)
            return 0
        if sub == "cancel":
            ok = store.cancel(args.job)
            print("Cancelled." if ok else "No open job with that id.")
            return 0 if ok else 2
    except claude_duet.ClaudeUnavailable as error:
        print(f"claude: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nstopped; parked jobs stay in `xenon claude jobs`.")
        return 130
    return 2


def _gmail(args: argparse.Namespace) -> int:
    from xenon import gmail

    sub = args.gmail_command
    if sub == "login":
        if args.client_file:
            try:
                client = gmail.read_client_file(args.client_file)
            except (OSError, ValueError) as error:
                print(f"gmail: {error}", file=sys.stderr)
                return 2
            # only the id and secret are kept, in %APPDATA%, never in the repo
            gmail._write_private(gmail.client_path(), client)
        client = gmail.load_client()
        if client is None:
            print("gmail: no OAuth client yet. Create a Desktop-app client in Google Cloud (Gmail API enabled), "
                  "download its JSON, then run: xenon gmail login --client-file <file>", file=sys.stderr)
            return 2
        print("Opening Google's sign-in page in your browser...", flush=True)
        try:
            gmail.login(client)
            account = gmail.GmailClient.from_disk().account()
        except Exception as error:
            print(f"gmail: {error}", file=sys.stderr)
            return 1
        print(f"Connected: {account}")
        return 0
    if sub == "logout":
        print("Forgot the saved Gmail login." if gmail.forget_tokens() else "Gmail was not connected.")
        return 0
    if sub == "status":
        try:
            print(f"Connected: {gmail.GmailClient.from_disk().account()}")
            return 0
        except gmail.NotConnected:
            print(gmail.NOT_CONNECTED)
            return 1
        except (gmail.GmailError, OSError) as error:
            print(f"gmail: {error}", file=sys.stderr)
            return 1
    if sub in {"unread", "latest"}:
        print(gmail.run_read(gmail.MailCommand(sub)))
        return 0
    if sub == "search":
        try:
            mails = gmail.GmailClient.from_disk().search(" ".join(args.query), 10)
        except gmail.NotConnected:
            print(gmail.NOT_CONNECTED)
            return 1
        except (gmail.GmailError, OSError) as error:
            print(f"gmail: {error}", file=sys.stderr)
            return 1
        for m in mails:
            print(f"{'*' if m.unread else ' '} {m.date[:16]:<16}  {(m.sender or m.address)[:28]:<28}  {m.subject}")
        return 0
    return 2


def _verify(args: argparse.Namespace) -> int:
    from xenon.verify import report, run

    if getattr(args, "stt_bench", False):
        return _stt_bench()
    everything = bool(getattr(args, "all", False))
    return report(
        run(
            speak=everything or bool(getattr(args, "speak", False)),
            record=everything or bool(getattr(args, "mic", False)),
            duck=everything or bool(getattr(args, "duck", False)),
            noise=bool(getattr(args, "noise", False)),
            latency=bool(getattr(args, "latency", False)),
        )
    )


def _stt_bench() -> int:
    """`xenon verify --stt-bench`: the old hint against the vocabulary hint,
    on synthetic commands (clean, quiet, noisy); no microphone needed."""
    from xenon import speech_bench
    from xenon.audio import WhisperTranscriber

    model = os.environ.get("XENON_WHISPER_MODEL", "base.en")
    device = os.environ.get("XENON_WHISPER_DEVICE", "cpu")
    compute = os.environ.get("XENON_WHISPER_COMPUTE", "int8")
    wake = os.environ.get("XENON_WAKE_WORD", "xenon")
    try:
        beam = int(os.environ.get("XENON_WHISPER_BEAM", "1"))
    except ValueError:
        beam = 1
    settings = {
        f"{model}, wake-word hint only": WhisperTranscriber(model, device, compute, initial_prompt=_whisper_hint(wake), beam_size=beam),
        f"{model}, your vocabulary (in use)": WhisperTranscriber(
            model, device, compute, initial_prompt=os.environ.get("XENON_WHISPER_PROMPT") or _speech_prompt(wake), beam_size=beam),
    }
    print("Synthesising test commands with the SAPI voices and transcribing them (a minute or two)...", flush=True)
    scores = speech_bench.run(settings)
    print(speech_bench.format_scores(scores))
    for score in scores[-1:]:
        for said, heard in score.misses:
            print(f"  missed  {said!r} -> {heard!r}")
    return 0


def _audio(args: argparse.Namespace) -> int:
    from xenon import audio_settings

    if getattr(args, "settings", False):
        try:
            from xenon.audio_settings_ui import AudioSettingsWindow
        except ImportError as error:
            print(f"the audio settings window needs tkinter: {error}", file=sys.stderr)
            return 2
        AudioSettingsWindow().run()
        return 0

    settings = audio_settings.load()
    changed = False

    if getattr(args, "input", None) is not None:
        index = audio_settings.resolve_input(args.input)
        if index is None:
            print(f"no input device matches {args.input!r}; try `xenon audio --list`", file=sys.stderr)
            return 1
        settings.input = audio_settings.describe_input(index)
        changed = True
        print(f"input  -> {settings.input} (#{index})")

    if getattr(args, "output", None) is not None:
        from xenon.audio import list_outputs

        wanted = str(args.output).lower()
        match = next((name for name in list_outputs() if wanted in name.lower()), None)
        if match is None:
            print(f"no output matches {args.output!r}; try `xenon audio --list`", file=sys.stderr)
            return 1
        settings.output = match
        changed = True
        print(f"output -> {match}")

    if changed:
        path = audio_settings.save(settings)
        print(f"saved {path}; restart the orb to use it")

    if getattr(args, "list", False):
        print("inputs:")
        for index, name in audio_settings.input_devices():
            print(f"  {index:>2}  {name}")
        print("outputs (SAPI):")
        for name in audio_settings.output_devices():
            print(f"      {name}")
    elif not changed and not getattr(args, "test", False):
        from xenon.audio import default_output

        selected_in = audio_settings.current_input()
        selected_name = audio_settings.describe_input(selected_in)
        if selected_name:
            print(f"input : {selected_name} (#{selected_in})")
        else:
            index, name = audio_settings.default_input()
            print(f"input : system default: {name or 'unknown'} (#{index})")
        print(f"output: {audio_settings.current_output() or default_output() or 'system default'}")
        print("change with `xenon audio --input <name|index> --output <name>`")
        print("or open the window with `xenon audio --settings`")

    if getattr(args, "test", False):
        spoken, peak = audio_settings.test(settings.input or None, settings.output or None)
        heard = "no signal" if peak is None else f"peak {peak:.3f}"
        print(f'spoke "{spoken}" and recorded the selected microphone ({heard})')
        print("if you did not hear it, pick another output: xenon audio --list")
    return 0


def _claim_orb_mutex() -> bool:
    """One orb per session: a second one would fight over the same hotkeys."""
    global _ORB_MUTEX
    import ctypes

    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        handle = kernel32.CreateMutexW(None, False, ORB_MUTEX_NAME)
        if not handle:
            return True  # cannot tell: let it run rather than refuse to start
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return False
        _ORB_MUTEX = handle  # held for the life of the process
        return True
    except Exception:
        return True


def _tell_running_orb(text: str) -> bool:
    """Send one of Xenon's own commands to the orb that is already running.

    The orb's little local server (``remote``) answers ``/api/cmd`` with the
    key from ``%APPDATA%\\xenon\\remote.json``, and "listen now" is one of the
    commands it already understands.
    """
    try:
        import json as _json
        import urllib.request

        from xenon import remote

        key = str(remote.load_config().get("key", ""))
        if not key:
            return False
        request = urllib.request.Request(
            f"http://127.0.0.1:{remote.PORT}/api/cmd",
            data=_json.dumps({"text": text}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Xenon-Key": key},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            return 200 <= int(getattr(response, "status", 0)) < 300
    except Exception:
        return False


def _voice_wanted(args: argparse.Namespace) -> bool:
    """Xenon keeps its ears open unless told otherwise.

    Waiting for its name all day is the point of the orb, so voice starts with
    it. ``--no-voice`` or ``XENON_VOICE_AUTO=0`` leaves the microphone off
    until the Voice button or Ctrl+Alt+V switches it on.
    """
    if getattr(args, "no_voice", False):
        return False
    setting = os.environ.get("XENON_VOICE_AUTO", "1").strip().lower()
    return setting not in {"0", "off", "false", "no"}


def _orb(args: argparse.Namespace) -> int:
    if not is_windows():
        print("xenon orb requires Windows", file=sys.stderr)
        return 2
    try:
        from xenon.orb import OrbApp
    except ImportError as error:
        print(f"the orb needs Pillow: pip install -e \".[capture]\" ({error})", file=sys.stderr)
        return 2

    if getattr(args, "startup", None):
        return _orb_startup(args.startup == "on")

    wants_voice = _voice_wanted(args)
    if not _claim_orb_mutex():
        # Already floating: talk to that one instead of starting a twin that
        # grabs no hotkeys and shows a second tray icon.
        if wants_voice and _tell_running_orb("listen now"):
            print("Xenon is already running; it is listening now.", flush=True)
        else:
            print("Xenon is already running (tray icon). Use its menu, or Ctrl+Alt+X / Ctrl+Alt+V.",
                  file=sys.stderr, flush=True)
        return 0

    config = chat_config_from_env()
    if config is None:
        print(_NO_MODEL + " Search and app launching still work.", file=sys.stderr)
    app = OrbApp(
        lambda: _OrbBackend(config),
        _orb_voice_runner(config),
        task_services=_orb_task_services(config),
    )
    _start_phone_access(app, config)
    try:
        _start_claude_duet(app)
    except Exception as error:  # the orb runs without the duet rather than not at all
        print(f"claude duet: {error}", file=sys.stderr)
    from xenon import music_settings

    if music_settings.load().start_with_orb and os.environ.get("XENON_MUSIC_WIDGET", "").strip().lower() not in {"0", "off", "false", "no"}:
        from xenon.orb import start_music_widget_async

        app.root.after(1500, lambda: start_music_widget_async(app))
    if wants_voice:
        app.root.after(1200, lambda: app._toggle_voice() if app._voice_runner is not None else None)
    print(
        "orb running: "
        + ("listening for its name, " if wants_voice else "")
        + "hover for options, drag to move, Ctrl+Alt+X to ask "
        "(\"do ...\" runs a task), Ctrl+Alt+V for voice, Ctrl+Alt+Esc stops a task, "
        "Close to quit",
        flush=True,
    )
    app.run()
    if sys.stdout:
        sys.stdout.flush()
    # The mic and COM threads can sit in native calls for a while; the window
    # is gone and state is saved, so end the process now instead of waiting.
    os._exit(0)


def _music_widget(args: argparse.Namespace) -> int:
    if not is_windows():
        print("xenon music-widget requires Windows", file=sys.stderr)
        return 2
    if getattr(args, "overlay", False):
        os.environ["XENON_MUSIC_OVERLAY"] = "1"
    if getattr(args, "settings", False):
        from xenon.music_settings_ui import SettingsWindow

        SettingsWindow().run()
        return 0
    try:
        from xenon.music_widget import MusicWidget
    except ImportError as error:
        print(
            "the music widget needs Pillow, numpy and pyaudiowpatch: "
            f"pip install -e \".[music]\" ({error})",
            file=sys.stderr,
        )
        return 2

    widget = MusicWidget()
    print(
        "music widget running on the wallpaper — Ctrl+Alt+Shift+M toggles the "
        "click-through overlay, Ctrl+C to quit",
        flush=True,
    )
    try:
        if not widget.start():
            print("the music widget could not start (see messages above)", file=sys.stderr)
            return 1
        import time as _time

        while True:
            _time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        widget.stop()
    return 0


def _orb_startup(enable: bool) -> int:
    from xenon import startup

    if not enable:
        if startup.disable():
            print(f"removed {startup.shortcut_path()}")
        else:
            print("the orb was not set to start at sign-in")
        return 0
    try:
        path = startup.enable()
    except Exception as error:
        print(f"could not create the startup shortcut: {error}", file=sys.stderr)
        return 1
    print(f"the orb will start when you sign in ({path})")
    # A process started at sign-in only sees variables saved with setx, not
    # ones set in this terminal session.
    if startup.key_only_in_this_session():
        print(
            "note: your model key is only set in this terminal. Save it so the "
            "startup orb sees it, e.g.:  setx GROQ_API_KEY \"gsk_...\"",
            file=sys.stderr,
        )
    return 0


def _render_search(query: str) -> int:
    try:
        results = websearch.search(query, limit=5)
    except (websearch.SearchUnavailable, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1

    if not results:
        print("no results")
        return 0
    for index, result in enumerate(results, 1):
        print(f"{index}. {result.title}")
        print(f"   {result.url}")
        if result.snippet:
            print(f"   {result.snippet}")
    return 0


def _search(args: argparse.Namespace) -> int:
    query = " ".join(args.query).strip()
    if not query:
        print("search needs a query", file=sys.stderr)
        return 2
    return _render_search(query)


def _print_plan(goal: str, actions) -> None:
    print(f"plan for: {goal}")
    for index, action in enumerate(actions, start=1):
        detail = " ".join(
            part
            for part in (
                f"target={action.target!r}" if action.target else "",
                f"value={action.value!r}" if action.value else "",
            )
            if part
        )
        note = f"  # {action.reason}" if action.reason else ""
        print(f"  {index}. {action.kind} {detail}{note}")


def _confirmed(args: argparse.Namespace) -> bool:
    """Plan-level yes. It only ever covers LOCAL steps (see ``_cli_approver``):
    a blanket --yes or 'y' is not a confirm card, so it cannot send."""
    if args.yes:
        return True
    try:
        reply = input("Run this plan? [y/N] ").strip().lower()
    except EOFError:
        reply = ""
    return reply in {"y", "yes"}


NEEDS_ORB = "needs the orb: start it to approve messages"
SENT_TO_ORB = "Sent to the orb for confirmation"


CLI_NEEDS_CARD = "needs a confirm card, which the command line cannot show"


def _cli_approver(action, risk, reason: str = "") -> bool:
    """--yes / 'y' approve READ and LOCAL only; OUTWARD and worse need a card.

    A LOCAL step whose reason starts with "card:" (a write outside his
    words, typing into a messenger or browser, an app outside the task's
    allowlist) needs a one-tap card on the orb; a blanket --yes is not one,
    so the CLI refuses it and says why.
    """
    from xenon.actions import ApprovalRefused, needs_card

    if risk is Risk.READ:
        return True
    if risk is not Risk.LOCAL:
        return False
    if needs_card(risk, reason):
        raise ApprovalRefused(f"refused: {reason.removeprefix('card:').strip()} ({CLI_NEEDS_CARD})")
    return True


# Names that tell the CLI pre-flight which app a plan step will land in.
# Unknown names fall back to "<last title word>.exe"; the live check at
# execution time stays the real guard, this only refuses early.
_PREDICT_IMAGES = {
    "whatsapp": "WhatsApp.Root.exe", "telegram": "Telegram.exe", "discord": "Discord.exe",
    "teams": "ms-teams.exe", "slack": "slack.exe", "signal": "Signal.exe", "outlook": "olk.exe",
    "claude": "claude.exe", "chrome": "chrome.exe", "edge": "msedge.exe", "firefox": "firefox.exe",
    "brave": "brave.exe", "opera": "opera.exe", "gmail": "chrome.exe", "mail": "olk.exe",
    "terminal": "WindowsTerminal.exe", "powershell": "powershell.exe", "cmd": "cmd.exe",
}


def _predicted_image(target: str) -> str:
    """The process an open/focus target will bring up, or "" when unknown.

    Comms, browsers and shells are checked first, so "Notepad - WhatsApp"
    predicts WhatsApp. A name nobody listed predicts "" (an unidentified
    app), which the classifier treats like comms: guessing "<name>.exe"
    would call an unknown window an ordinary local app, the looser answer.
    """
    lowered = (target or "").lower()
    for hints in (_PREDICT_IMAGES, _APP_ALIASES):
        for hint, image in hints.items():
            if re.search(rf"\b{re.escape(hint)}\b", lowered):
                return image
    return ""


def _preflight(goal: str, actions, backend, origin: str = "cli"):
    """The first step the CLI may not run, as ``(index, action, risk, reason)``.

    Classified before anything runs, against where each step will land
    (the live foreground, then whatever an open/focus step brings up), so
    "open whatsapp, type hi, press enter" is refused before "hi" is typed.
    """
    from xenon.actions import ActionContext, classify

    ctx = None
    live = getattr(backend, "live_context", None)
    if callable(live) and actions:
        try:
            ctx = live(actions[0])
        except Exception:
            ctx = None
    if ctx is None:
        # Foreground unknown: an unidentified app (strict), but with his words
        # and the real origin, so a model's open_app gets the catalog-only rule.
        ctx = ActionContext(user_words=goal, origin=origin)
    for index, action in enumerate(actions, start=1):
        kind = action.kind.strip().lower()
        risk, reason = classify(action, ctx)
        if risk not in (Risk.READ, Risk.LOCAL):
            return index, action, risk, reason
        if kind in {"open_app", "focus_window"}:
            ctx = ActionContext(
                process_image=_predicted_image(action.target),
                window_title=action.target,
                user_words=goal,
                origin=origin,
            )
        elif kind == "type_text":
            # Typing means focus is in something that takes text.
            from dataclasses import replace

            ctx = replace(ctx, focused_role=ctx.focused_role or "document")
    return None


def _describe_step(action) -> str:
    detail = action.value or action.target
    return f"{action.kind} {detail!r}" if detail else action.kind


def _refuse_or_hand_off(goal: str, index: int, action, risk: Risk, reason: str) -> int:
    """OUTWARD/DESTRUCTIVE: the orb shows a card, or the CLI refuses."""
    if risk is Risk.DENIED:
        print(f"refused at step {index} ({_describe_step(action)}): {reason}", file=sys.stderr)
        return 1
    try:
        from xenon import ipc

        task_id = ipc.send_task(goal)
    except Exception:
        task_id = None
    if task_id:
        print(SENT_TO_ORB)
        return 0
    print(f"refused at step {index} ({_describe_step(action)}): {reason}")
    print(NEEDS_ORB, file=sys.stderr)
    return 1


def _cli_task_context(origin: str = "cli", goal: str = "", tainted: bool = False, apps=()):
    """Task facts for a CLI run: who asked, his words, the apps he named
    (plus any the deterministic parser took from his words), and taint."""
    from xenon.actions import ActionContext

    allowlist = set(_allowlist_for(goal))
    allowlist.update(str(app) for app in apps if str(app or "").strip())
    return ActionContext(
        user_words=goal, origin=origin, tainted=bool(tainted), allowlist=frozenset(allowlist)
    )


def _cli_backend(origin: str = "cli", goal: str = "", tainted: bool = False, apps=()):
    """The ordinary (non-committing) backend, told who asked and his words."""
    from xenon.windows_actions import WindowsActionBackend

    try:
        return WindowsActionBackend(task_context=_cli_task_context(origin, goal, tainted, apps))
    except TypeError:  # a stand-in backend that takes no arguments
        return WindowsActionBackend()


def _cli_agent_refusal() -> str | None:
    """XENON_AGENT=off and running elevated stop every CLI agent path."""
    from xenon.killswitch import agent_allowed

    try:
        allowed, why = agent_allowed()
    except Exception as error:  # an unreadable switch counts as off
        return f"could not read the agent switch: {error}"
    return None if allowed else (why or "agent features are switched off")


def _run_actions(
    goal: str, actions, args: argparse.Namespace, verifier=None, backend=None, task_context=None
) -> int:
    from xenon.actions import FileVerifier
    from xenon.windows_actions import ForegroundTitleVerifier

    if args.expect_title:
        verifier = ForegroundTitleVerifier(args.expect_title)
    elif args.expect_file:
        verifier = FileVerifier(args.expect_file, args.expect_text)

    if backend is None:
        backend = _cli_backend(goal=goal)
    live = getattr(backend, "live_context", None)
    outcome = TaskRunner(
        ApprovalPolicy(),
        backend,
        approver=_cli_approver,
        verifier=verifier,
        # Without a live reader the task facts are all there is: classified
        # as an unidentified foreground with his words and allowlist.
        context_provider=live if callable(live) else (
            lambda _action: task_context if task_context is not None else _cli_task_context(goal=goal)
        ),
    ).run(goal, actions)

    print(f"status: {outcome.status}")
    for step in outcome.steps:
        result = step.result.detail if step.result is not None else "not run"
        print(f"  - {step.action.kind}: {result}")
    if outcome.detail:
        print(f"detail: {outcome.detail}")
    refused = outcome.steps[-1] if outcome.steps else None
    if (
        outcome.status == "denied"
        and refused is not None
        and refused.approved is False
        and refused.risk in (Risk.OUTWARD, Risk.DESTRUCTIVE)
    ):
        # Discovered only at run time (the window was not what the plan
        # expected). Earlier steps already ran, so the goal is not re-sent.
        print(f"refused at step {len(outcome.steps)} ({_describe_step(refused.action)}): {NEEDS_ORB}",
              file=sys.stderr)
    return 0 if outcome.status == "succeeded" else 1


def _recognised(command: str) -> bool:
    """Can a deterministic parser run this? (Keeps the router honest.)"""
    from xenon import brightness, music, orb_commands, quick

    command = _without_wake(command)
    if _habit_rewrite(command) is not None:
        return True
    return any(
        parser(command) is not None
        for parser in (quick.parse, orb_commands.parse, brightness.parse, music.parse, fastpath.parse)
    )


def _context_kwargs() -> dict:
    """What every Assistant gets so it follows the conversation and knows
    the user's habits (learned locally; only a short summary is sent)."""
    from xenon import conversation, learning

    return {"history": conversation.shared(), "profile": learning.summary}


def _router_context() -> str:
    """Background for the router: the last few turns (so "play that again"
    or "turn it up" resolve) and the habits summary (so "my usual" does)."""
    from xenon import conversation, learning

    parts = []
    recent = conversation.shared().as_text(3)
    if recent:
        parts.append("Recent conversation:\n" + recent)
    habits = learning.summary()
    if habits:
        parts.append("What Xenon knows about the user's habits: " + habits[:400])
    return "\n\n".join(parts)


def _habit_rewrite(command: str) -> str | None:
    """"play my usual" / "play that again" / "more like this" -> a concrete
    play command from what the user actually listens to."""
    from xenon import learning

    store = learning.store()
    if store is None:
        return None
    try:
        return store.rewrite_music_request(command)
    except Exception:
        return None


class _NoScreen:
    """Observer for phone requests: answers never read the laptop screen
    (a leaked phone link must not become a window onto it)."""

    def observe(self):
        from xenon.screen import ScreenContext

        return ScreenContext(app_name="", title="", text="", used_vision=False)


def _remote_handler(config):
    """What a phone request may run (see ``remote``): Xenon's own controls
    (not "forget my history"), habits, music, volume and timers, then the
    model's reading of the request limited to those, then a short answer
    that never sees the screen. No fastpath (opening apps, web search) and
    no tasks."""
    import threading as _threading

    from xenon import brightness, music, orb_commands, quick

    chat = OpenAICompatibleChat(config) if config is not None else None
    local = _threading.local()

    def phone_parsers(command: str) -> bool:
        command = _without_wake(command)
        control = orb_commands.parse(command)
        if control is not None:
            return control.kind != "forget_history"
        return (_habit_rewrite(command) is not None or quick.parse(command) is not None
                or brightness.parse(command) is not None or music.parse(command) is not None)

    def run(command: str) -> str | None:
        command = _without_wake(command)
        control = orb_commands.parse(command)
        if control is not None:
            if control.kind == "forget_history":
                return "Forgetting your history only works at the laptop."
            return orb_commands.run(control, "remote")
        command = _habit_rewrite(command) or command
        for parse, execute in ((quick.parse, quick.run), (brightness.parse, brightness.run)):
            parsed = parse(command)
            if parsed is not None:
                return execute(parsed)
        parsed = music.parse(command)
        if parsed is not None:
            return music.MusicController.from_env().run(parsed)
        return None

    def handle(text: str) -> str:
        reply = run(text)
        understood = None
        if reply is None and chat is not None:
            from xenon import router

            understood = router.route(_without_wake(text), chat.complete, phone_parsers, _router_context())
            if understood:
                reply = run(understood)
        if reply is None:
            if config is None:
                return "I can do music, game mode and the widget from here. Questions need a model set up."
            assistant = getattr(local, "assistant", None)
            if assistant is None:
                assistant = local.assistant = Assistant(
                    _NoScreen(), None, OpenAICompatibleChat(config),
                    max_memories=0, max_context_chars=0, **_context_kwargs())
            reply = assistant.ask(text, brief=True).text
        _remember_exchange(text, reply, "command" if understood or reply else "chat", "remote")
        return reply

    return handle


def _phone_status(app) -> dict:
    """What the phone page shows: modes, what is playing, laptop time."""
    import time as _time

    from xenon import learning

    now = None
    store = learning.store()
    try:
        now = store.now_playing() if store is not None else None
    except Exception:
        now = None
    from xenon.untrusted import strip_invisible
    from xenon.identity import display_name

    return {
        "name": display_name(),
        "game": bool(getattr(app, "game_mode", False)),
        "xtreme": bool(getattr(app, "xtreme", False)),
        "widget": bool(app.music_widget_running()) if hasattr(app, "music_widget_running") else False,
        "track": strip_invisible(now["title"])[:80] if now else "",
        "artist": strip_invisible(now["artist"])[:60] if now else "",
        "playing": bool(now and now["playing"]),
        "time": _time.strftime("%H:%M"),
        # For Xenon Core: what the orb is doing and how loud the music is.
        "orb": str(getattr(getattr(app, "model", None), "state", "") or ""),
        "energy": _music_energy(app),
        # For Xenon Holo's panels.
        "cpu": _cpu_percent(),
        "ram": _ram_percent(),
        "top": _top_artists(),
    }


_TOP_CACHE: list = [0.0, []]


def _top_artists() -> list:
    """Your top artists (habit store), refreshed at most once a minute."""
    import time as _time

    from xenon import learning
    from xenon.untrusted import strip_invisible

    if _time.monotonic() - _TOP_CACHE[0] > 60:
        _TOP_CACHE[0] = _time.monotonic()
        try:
            store = learning.store()
            _TOP_CACHE[1] = [strip_invisible(a)[:40] for a, _n in (store.top_artists(limit=4) if store else [])]
        except Exception:
            _TOP_CACHE[1] = []
    return list(_TOP_CACHE[1])


def _cpu_percent() -> float:
    try:
        import psutil

        return round(psutil.cpu_percent(None), 1)
    except Exception:
        return 0.0


def _ram_percent() -> float:
    try:
        import psutil

        return round(psutil.virtual_memory().percent, 1)
    except Exception:
        return 0.0


def _music_energy(app) -> float:
    """0..1 loudness of the music right now (the widget's bass bars)."""
    widget = getattr(app, "music_widget", None)
    bars = list(getattr(widget, "_bars", []) or [])[:12] if widget is not None else []
    return round(min(1.0, sum(bars) / len(bars) * 1.4), 3) if bars else 0.0


def _start_phone_access(app, config) -> None:
    """Phone -> VM -> this laptop (see ``remote``). Off with
    XENON_REMOTE=off or "enabled": false in %APPDATA%\\xenon\\remote.json."""
    if os.environ.get("XENON_REMOTE", "").strip().lower() in {"0", "off", "false", "no"}:
        return
    try:
        from xenon import remote

        settings = remote.load_config()
        if not settings.get("enabled", True):
            return
        server = remote.RemoteServer(
            _remote_handler(config), settings["key"],
            status=lambda: _phone_status(app),
        )
        if not server.start():
            return
        app.hud_url = remote.hud_url(settings["key"])
        app.core_url = remote.core_url(settings["key"])
        app.holo_url = remote.holo_url(settings["key"])
        vm = settings.get("vm") or remote.VM
        if not vm:
            print('phone access: set "vm" (user@host) in %APPDATA%/xenon/remote.json', file=sys.stderr, flush=True)
            return
        tunnel = remote.Tunnel(key_file=settings.get("ssh_key"), vm=vm)
        tunnel.start()
        app.phone = (server, tunnel, settings["key"])
        print("phone access: on (tray > Copy phone link)", flush=True)
    except Exception as error:
        print(f"phone access unavailable: {error}", file=sys.stderr, flush=True)


def _remember_exchange(user: str, reply: str, kind: str, origin: str, private: bool = False) -> None:
    """One place that records each exchange: the conversation memory (so
    follow-ups resolve) and the habit store's request log."""
    try:
        from xenon import conversation, learning

        if user and reply is not None:
            conversation.shared().add(user, reply, kind=kind, private=private)
        store = learning.store()
        if store is not None and learning.enabled():
            store.log_request(user, kind, ok=bool(reply), origin=origin)
    except Exception:
        pass


def _smart_reply(text: str, model=None, origin: str = "typed",
                 control_origin: str | None = None) -> tuple[str | None, str | None]:
    """Run a request as a command if possible: instant parsers first, then
    the model's reading of it. Returns (reply, understood_command).

    ``control_origin`` is who asked, for Xenon's own switches (game mode,
    Xtreme): heard in the background ("voice-ambient") they are refused."""
    control = control_origin or origin
    reply = _voice_fast_reply(text, origin=origin, control_origin=control)
    if reply is not None or model is None:
        return reply, None
    from xenon import router

    command = router.route(_without_wake(text), model.complete, _recognised, _router_context())
    if command is None:
        return None, None
    # A routed command is the model's reading of his words, so it gets the
    # stricter origin.
    routed = "model" if origin == "typed" else origin
    return _voice_fast_reply(command, origin=routed,
                             control_origin="model" if control == "typed" else control), command


def _voice_fast_reply(
    command: str, backend=None, search_fn=None, music_controller=None, origin: str = "typed",
    control_origin: str | None = None,
) -> str | None:
    """Run open/focus/search/music without a model, or return None otherwise.

    Only these deterministic intents auto-approve. Typing, key presses, and
    file writes still go through the normal approval path (or the model).
    """
    from xenon import music

    from xenon import quick

    command = _without_wake(command)
    quick_command = quick.parse(command)
    if quick_command is not None:
        return quick.run(quick_command)
    # Xenon's own controls (game/Xtreme mode, the music widget and its
    # settings, learning) before brightness and fastpath, which would read
    # "make the glow brighter" / "start xtreme" as something else.
    from xenon import orb_commands

    control = orb_commands.parse(command)
    if control is not None:
        return orb_commands.run(control, control_origin or origin)
    # Habit phrases ("play my usual", "play that again") become a concrete
    # play command before the music parser reads "usual" as a playlist.
    rewritten = _habit_rewrite(command)
    if rewritten:
        command = rewritten
    from xenon import brightness

    bright = brightness.parse(command)
    if bright is not None:
        return brightness.run(bright)
    music_command = music.parse(command)
    if music_command is not None:
        controller = music_controller or music.MusicController.from_env()
        return controller.run(music_command)
    from xenon import gmail

    mail_command = gmail.parse(command)
    if mail_command is not None:
        if mail_command.kind == "send":
            # Sending needs the orb's approval card; this path has none.
            return "Sending email needs the orb: say it there and approve the card."
        return gmail.run_read(mail_command)
    from xenon import claude_duet

    if claude_duet.parse_ask(command) is not None:
        return 'Asking Claude runs in the orb (say it there), or type: xenon claude ask "..."'

    fast = fastpath.parse(command)
    if fast is None:
        return None

    if fast.kind == "search":
        fetch = search_fn or websearch.search
        try:
            results = fetch(fast.target, limit=1)
        except (websearch.SearchUnavailable, ValueError):
            return "Search is unavailable right now."
        if not results:
            return f"I found nothing for {fast.target}."
        top = results[0]
        snippet = re.sub(r"\s+", " ", top.snippet).strip()
        reply = f"Top result: {top.title}."
        if snippet:
            reply += f" {snippet}"
        return reply[:260]

    action = fast.action()
    if action is None:
        return None

    from xenon.actions import ActionContext

    # Only open/focus get here, and only READ/LOCAL may run unasked; the
    # origin makes voice requests name a catalog app, never a path or link.
    # The backend gets the same facts, so its own launch rules match.
    # The deterministic parser took the target from his words, so it is in
    # the task's allowlist.
    request_context = ActionContext(
        user_words=command, origin=origin,
        allowlist=frozenset(_allowlist_for(command) | {action.target}),
    )
    if backend is None:
        backend = _cli_backend(origin=origin, goal=command, apps=(action.target,))
    outcome = TaskRunner(
        ApprovalPolicy(),
        backend,
        approver=_cli_approver,
        context_provider=lambda _action: request_context,
    ).run(command, [action])

    ok = bool(outcome.steps) and all(
        step.result is not None and step.result.ok for step in outcome.steps
    )
    if ok:
        if fast.kind == "open_app":
            return f"Opened {fast.label or fast.target}."
        return f"Switched to {fast.target}."
    return f"Couldn't do that: {outcome.detail or 'the action failed'}"


def _without_wake(text: str) -> str:
    """Drop the wake word from typed requests too ("open chrome xenon")."""
    from xenon.wake import strip_wake_word

    aliases = tuple(
        part.strip()
        for part in os.environ.get("XENON_WAKE_ALIASES", "").split(",")
        if part.strip()
    )
    return strip_wake_word(text, os.environ.get("XENON_WAKE_WORD", "xenon"), aliases)


def _whisper_hint(wake_word: str) -> str:
    """Spelling hint for Whisper. Listing aliases here made it echo them back
    on short clips ("Xenon, zenon, see none."), so it is just the name."""
    return f"Hey {wake_word.capitalize()}."


def _speech_prompt(wake_word: str) -> str:
    """Whisper's spelling hint: wake word, apps, contacts, top artists."""
    try:
        from xenon.speech_vocab import build_prompt

        return build_prompt(wake_word)
    except Exception:
        return _whisper_hint(wake_word)


def _speakable(text: str) -> str:
    """Links, markdown, symbols and abbreviations rewritten to read aloud well."""
    from xenon.speech_text import for_speech

    return for_speech(text)


# After speech ends, Windows still has a moment of audio in its output buffer.
# The microphone is deaf for this long so that tail is never transcribed.
SPEECH_TAIL_S = 0.35
# A transcript that repeats what Xenon just said, this soon after saying it,
# is Xenon hearing itself (a headset leak, a speaker at volume, an echo).
ECHO_WINDOW_S = 8.0

_ECHO_WORDS = re.compile(r"[a-z0-9']+")


def _drain_tail(source, seconds: float = SPEECH_TAIL_S) -> None:
    """Read and throw away audio still playing after ``speak`` returned."""
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        try:
            if not source.read_frame():
                break
        except Exception:
            break


def _is_own_echo(transcript: str, spoken: str, threshold: float = 0.6) -> bool:
    """True when a transcript is mostly the reply Xenon just spoke aloud."""
    heard = _ECHO_WORDS.findall((transcript or "").lower())
    said = _ECHO_WORDS.findall((spoken or "").lower())
    if len(heard) < 3 or not said:
        return False
    if len(heard) > 2 * len(said) + 6:
        return False  # far longer than the reply: someone is talking over it
    common = set(heard) & set(said)
    return len(common) / len(set(heard)) >= threshold


def _do(args: argparse.Namespace) -> int:
    if not is_windows():
        print("xenon do requires Windows", file=sys.stderr)
        return 2

    goal = _without_wake(" ".join(args.goal))
    if not goal:
        print("do needs a goal", file=sys.stderr)
        return 2
    # Before routing or planning: XENON_AGENT=off, or an elevated (admin)
    # terminal, means no model-planned or agent step runs from here.
    refusal = _cli_agent_refusal()
    if refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 2

    # Common commands skip the model entirely: no cold start, no planning
    # round trip. The same approval/verification rules still apply.
    from xenon import music

    from xenon import quick

    if not _recognised(goal):
        do_config = chat_config_from_env()
        if do_config is not None:
            from xenon import router

            routed = router.route(goal, OpenAICompatibleChat(do_config).complete, _recognised)
            if routed:
                print(f"understood as: {routed}")
                goal = routed

    quick_command = quick.parse(goal)
    if quick_command is not None:
        print(f"fast path: {quick_command.kind}")
        if args.dry_run:
            return 0
        print(quick.run(quick_command))
        return 0

    from xenon import brightness

    bright = brightness.parse(goal)
    if bright is not None:
        print(f"fast path: brightness {bright.action}")
        if args.dry_run:
            return 0
        print(brightness.run(bright))
        return 0

    music_command = music.parse(goal)
    if music_command is not None:
        print(f"fast path (music): {music_command.kind} {music_command.query}".rstrip())
        if args.dry_run:
            return 0
        print(music.MusicController.from_env().run(music_command))
        return 0

    fast = fastpath.parse(goal)
    if fast is not None and fast.kind == "search":
        print(f"fast path: {goal}")
        if args.dry_run:
            return 0
        return _render_search(fast.target)

    if fast is not None and fast.kind in {"open_app", "focus_window"}:
        action = fast.action()
        assert action is not None
        print(f"fast path: {goal}")
        _print_plan(goal, [action])
        if args.dry_run:
            return 0
        backend = _cli_backend(goal=goal, apps=(action.target,))
        blocked = _preflight(goal, [action], backend)
        if blocked is not None:
            return _refuse_or_hand_off(goal, *blocked)
        if not _confirmed(args):
            print("cancelled")
            return 1
        default_title = fast.label if fast.kind == "open_app" else fast.target
        if fast.kind == "open_app":
            from xenon.windows_actions import DesktopTitleVerifier

            verifier = DesktopTitleVerifier(default_title)
        else:
            from xenon.windows_actions import ForegroundTitleVerifier

            verifier = ForegroundTitleVerifier(default_title)

        return _run_actions(
            goal, [action], args, verifier=verifier, backend=backend,
            task_context=_cli_task_context(goal=goal, apps=(action.target,)),
        )

    config = chat_config_from_env()
    if config is None:
        print(
            "no model configured; export GROQ_API_KEY or GEMINI_API_KEY (or set XENON_MODEL_PROVIDER=ollama) to plan tasks. See `python -m xenon providers`.",
            file=sys.stderr,
        )
        return 2

    from xenon.untrusted import redact_secrets

    context = _observer().observe()
    screen = f"{context.title}\n{context.text}"[:4000]
    planner = ModelPlanner(OpenAICompatibleChat(config))
    try:
        # Redacted here as well as inside the planner: the terminal this
        # runs from may have just printed a key.
        plan = planner.plan(goal, redact_secrets(screen))
    except (ChatUnavailable, PlannerError) as error:
        print(f"planning error: {error}", file=sys.stderr)
        return 1

    _print_plan(goal, plan.actions)
    if args.dry_run:
        return 0
    # The plan came from a model, so its open_app targets get the strict
    # (catalog-name-only) rules; it read the screen, so the task is tainted
    # and may only open or focus the apps he named.
    backend = _cli_backend(origin="model", goal=goal, tainted=bool(screen.strip()))
    blocked = _preflight(goal, plan.actions, backend, origin="model")
    if blocked is not None:
        return _refuse_or_hand_off(goal, *blocked)
    if not _confirmed(args):
        print("cancelled")
        return 1
    return _run_actions(
        goal, plan.actions, args, backend=backend,
        task_context=_cli_task_context("model", goal, tainted=bool(screen.strip())),
    )


def _spotify(args: argparse.Namespace) -> int:
    from xenon import music

    if args.spotify_command == "logout":
        print("logged out" if music.forget_tokens() else "was not logged in")
        return 0
    if args.spotify_command == "status":
        tokens = music.load_tokens()
        if tokens is None:
            print("not logged in; run `python -m xenon spotify login`")
            print("without a login, pause/next/previous still work through media keys")
            return 1
        try:
            devices = music.SpotifyClient(tokens).devices()
        except Exception as error:
            print(f"logged in, but Spotify did not answer: {error}", file=sys.stderr)
            return 1
        print(f"logged in ({music.token_path()})")
        if devices:
            for device in devices:
                marker = "*" if device.get("is_active") else " "
                print(f"{marker} {device.get('name')} ({device.get('type')})")
        else:
            print("no open Spotify devices; Xenon starts the desktop app when you play")
        return 0

    client_id = (args.client_id or os.environ.get("XENON_SPOTIFY_CLIENT_ID", "")).strip()
    redirect = os.environ.get("XENON_SPOTIFY_REDIRECT_URI", music.DEFAULT_REDIRECT)
    if not client_id:
        print(
            "Spotify needs your own (free) app id once:\n"
            "  1. Open https://developer.spotify.com/dashboard and create an app.\n"
            f"  2. Add this Redirect URI exactly: {redirect}\n"
            "  3. Tick 'Web API', save, and copy the Client ID.\n"
            "  4. Run: python -m xenon spotify login --client-id <id>\n"
            "     (or set XENON_SPOTIFY_CLIENT_ID).\n"
            "Playback control through the API needs Spotify Premium.",
            file=sys.stderr,
        )
        return 2
    print("opening the Spotify login page in your browser...", flush=True)
    try:
        music.login(client_id, redirect)
    except Exception as error:
        print(f"login failed: {error}", file=sys.stderr)
        return 1
    print(f"connected. Tokens saved to {music.token_path()} (delete with `xenon spotify logout`).")
    print('try: python -m xenon do "play my liked songs"')
    return 0


def _brightness(args: argparse.Namespace) -> int:
    from xenon import brightness

    level = args.level.strip().lower()
    if level == "list":
        displays = brightness.discover()
        if not displays:
            print("no controllable displays (turn on DDC/CI in the monitor's menu)")
            return 1
        wanted = brightness.target_kinds()
        for display in displays:
            used = "" if display.kind in wanted else "   (not targeted; XENON_BRIGHTNESS_TARGET=all to include)"
            print(f"{display.name} ({display.kind}): {display.get()}%{used}")
        return 0
    if level.rstrip("%").isdigit():
        reply = brightness.apply("set", int(level.rstrip("%")))
    elif level in {"min", "max", "up", "down", "toggle", "restore"}:
        reply = brightness.apply(level)
    else:
        print("use: list, min, max, up, down, toggle, restore or 0-100", file=sys.stderr)
        return 2
    print(reply)
    return 0 if not reply.startswith(("Couldn't", "I can't")) else 1


def _companion_url(path: str) -> str:
    from xenon.companion import DEFAULT_PORT

    port = int(os.environ.get("XENON_COMPANION_PORT", DEFAULT_PORT))
    return f"http://127.0.0.1:{port}{path}"


def _screens(args: argparse.Namespace) -> int:
    import json as _json
    import time as _time
    import urllib.request

    try:
        with urllib.request.urlopen(_companion_url("/screens"), timeout=3) as response:
            screens = _json.load(response)
    except Exception as error:
        print(f"the orb's companion server is not running ({error})", file=sys.stderr)
        return 1
    if not screens:
        from xenon.companion import lan_address

        print(f"no screens yet; open http://{lan_address()}:{_companion_url('').rsplit(':', 1)[1]} on the tablet")
        return 1
    for address, info in screens.items():
        age = _time.time() - info.get("last_seen", 0)
        status = "connected" if age < 10 else f"last seen {int(age)} s ago"
        size = f"{info.get('width', '?')}x{info.get('height', '?')} @{info.get('dpr', '?')}x"
        print(f"{address}: {status}, {size}, {info.get('fps', '?')} fps")
        print(f"    {info.get('agent', '')}")
    return 0


def _show(args: argparse.Namespace) -> int:
    import json as _json
    import urllib.request

    if args.clear:
        path, payload = "/clear", {}
    else:
        if args.image:
            kind, content = "image", args.image
        elif args.url:
            kind, content = "url", args.url
        else:
            kind, content = "text", " ".join(args.text)
        if not content.strip():
            print("nothing to show", file=sys.stderr)
            return 2
        path = "/show"
        payload = {"kind": kind, "content": content, "seconds": args.seconds, "title": args.title or ""}
    from xenon.companion import SECRET_HEADER, read_post_secret

    # POST /show and /clear need the running orb's per-boot secret, which it
    # writes to %LOCALAPPDATA%\Xenon\companion.key for this user only.
    secret = read_post_secret()
    if not secret:
        print("the orb's companion server is not running (no companion key)", file=sys.stderr)
        return 1
    request = urllib.request.Request(
        _companion_url(path), data=_json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", SECRET_HEADER: secret}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=3):
            pass
    except Exception as error:
        print(f"could not reach the companion screen: {error}", file=sys.stderr)
        return 1
    print("cleared" if args.clear else f"showing on the companion screen for {args.seconds:g} s")
    return 0


def _providers(args: argparse.Namespace) -> int:
    from xenon.providers import PROVIDER_PRESETS, key_is_set, settings_from_env

    settings = settings_from_env()
    for preset in PROVIDER_PRESETS.values():
        marker = "*" if settings is not None and settings.provider == preset.name else " "
        ready = "key set" if key_is_set(preset) else ", ".join(preset.key_envs)
        print(f"{marker} {preset.name:11} {preset.base_url}")
        print(f"    model: {preset.model}")
        print(f"    key:   {ready}")
        print(f"    {preset.note}")
        if preset.signup:
            print(f"    get a key: {preset.signup}")
    if settings is None:
        print(
            "\nNo provider configured. Set XENON_MODEL_PROVIDER=groq and "
            "GROQ_API_KEY=... (or export just GROQ_API_KEY)."
        )
    else:
        effort = (
            f" (reasoning effort: {settings.reasoning_effort})"
            if settings.reasoning_effort
            else ""
        )
        print(f"\nactive: {settings.provider} / {settings.model}{effort}")
        print("run `python -m xenon doctor` to confirm the key and model name work")
    return 0


def _apps(args: argparse.Namespace) -> int:
    from xenon.apps import default_catalog, launch

    catalog = default_catalog()
    query = " ".join(args.query).strip()
    if not query:
        entries = catalog.entries
        print(f"{len(entries)} launchable apps discovered")
        for entry in entries[:50]:
            print(f"  {entry.name}")
        if len(entries) > 50:
            print(f"  ... and {len(entries) - 50} more")
        return 0

    # Typed at the CLI, so it may name a path or an http(s) link.
    resolved = catalog.resolve(query, origin="cli")
    if resolved is None:
        print(f"no app matches {query!r}")
        return 1
    print(f"name:   {resolved.name}")
    print(f"source: {resolved.source}")
    if resolved.app_id:
        print(f"app id: {resolved.app_id}")
    if resolved.path:
        print(f"path:   {resolved.path}")
    if resolved.target:
        print(f"target: {resolved.target}")
    if args.launch:
        print(launch(resolved))
    return 0


def _notion(args: argparse.Namespace) -> int:
    env_config = notion_config_from_env()
    token = os.environ.get("XENON_NOTION_TOKEN", "")
    page = args.page or (env_config.root_page_id if env_config is not None else "")
    if not token or not page:
        print(
            "set XENON_NOTION_TOKEN and pass --page (or set XENON_NOTION_ROOT_PAGE)",
            file=sys.stderr,
        )
        return 2

    config = NotionConfig(token=token, root_page_id=page)
    with MemoryStore(os.environ.get("XENON_DB_PATH", DEFAULT_DB_PATH)) as store:
        try:
            result = sync_to_memory(NotionClient(config), store, page)
        except NotionUnavailable as error:
            print(f"notion error: {error}", file=sys.stderr)
            return 1

    print(
        f"source {result.source_id}: added={result.added} "
        f"updated={result.updated} unchanged={result.unchanged} "
        f"removed={result.removed}"
    )
    return 0


def _skills_root() -> str:
    return os.environ.get("XENON_SKILLS_DIR", "skills")


def _skills(args: argparse.Namespace) -> int:
    try:
        registry = SkillRegistry(_skills_root())
    except SkillError as error:
        print(f"skill error: {error}", file=sys.stderr)
        return 1

    if args.skills_command == "find":
        items = registry.find(" ".join(args.query))
    else:
        items = registry.catalog()

    if not items:
        print("no matching skills")
        return 0
    for metadata in items:
        print(f"{metadata.name}: {metadata.description}")
    return 0


def _memory(args: argparse.Namespace) -> int:
    with MemoryStore(os.environ.get("XENON_DB_PATH", DEFAULT_DB_PATH)) as store:
        if args.memory_command == "ingest":
            result = store.ingest_markdown(args.kind, args.root)
            print(
                f"source {result.source_id}: added={result.added} "
                f"updated={result.updated} unchanged={result.unchanged} "
                f"removed={result.removed}"
            )
            return 0

        if args.memory_command == "import":
            path = args.path or os.environ.get(
                f"XENON_{args.kind.upper()}_EXPORT_DIR", ""
            )
            if not path:
                print(
                    f"pass --path or set XENON_{args.kind.upper()}_EXPORT_DIR",
                    file=sys.stderr,
                )
                return 2
            try:
                result = ingest_export(store, args.kind, path)
            except (ExportFormatError, FileNotFoundError) as error:
                print(f"import error: {error}", file=sys.stderr)
                return 1
            print(
                f"source {result.source_id}: added={result.added} "
                f"updated={result.updated} unchanged={result.unchanged} "
                f"removed={result.removed}"
            )
            return 0

        hits = store.search(args.query, limit=args.limit)
        if not hits:
            print("no matches")
            return 0
        for hit in hits:
            print(f"[{hit.source_kind}] {hit.title}")
            print(f"  {hit.path}")
            print(f"  {hit.snippet}")
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="xenon", description="Local screen-aware assistant")
    subparsers = parser.add_subparsers(dest="command", required=True)

    screen = subparsers.add_parser("screen", help="describe the active window")
    screen.set_defaults(handler=_screen)

    doctor = subparsers.add_parser(
        "doctor", help="check screen, model, memory, voice, and skills"
    )
    doctor.set_defaults(handler=_doctor)

    ask = subparsers.add_parser("ask", help="answer a question from screen and memory")
    ask.add_argument("question", nargs="+")
    ask.add_argument("--skill", default="", help="load one Agent Skill by name")
    ask.set_defaults(handler=_ask)

    do = subparsers.add_parser("do", help="plan and run an approved desktop task")
    do.add_argument("goal", nargs="+")
    do.add_argument("--dry-run", action="store_true", help="print the plan only")
    do.add_argument("--yes", action="store_true", help="skip the plan confirmation")
    do.add_argument("--expect-title", default="", help="verify the foreground title contains this")
    do.add_argument("--expect-file", default="", help="verify this file exists afterwards")
    do.add_argument("--expect-text", default="", help="verify the file contains this text")
    do.set_defaults(handler=_do)

    ui = subparsers.add_parser("ui", help="open the always-on-top command box")
    ui.add_argument(
        "--no-topmost", action="store_true", help="let other windows cover the box"
    )
    ui.set_defaults(handler=_ui)

    orb = subparsers.add_parser(
        "orb", help="open the minimized floating orb (hover for options)"
    )
    orb.add_argument(
        "--startup", choices=("on", "off"),
        help="start the orb when you sign in to Windows (no console window)",
    )
    orb.add_argument(
        "--voice", action="store_true",
        help="listening for its name is the default: this keeps working and is accepted for scripts",
    )
    orb.add_argument(
        "--no-voice", action="store_true",
        help="open the orb with the microphone off (XENON_VOICE_AUTO=0 does the same)",
    )
    orb.set_defaults(handler=_orb)

    music_widget = subparsers.add_parser(
        "music-widget",
        help="desktop music interface on the wallpaper (lyrics, orb, visualizer)",
    )
    music_widget.add_argument(
        "--settings", action="store_true",
        help="open the settings window (changes apply live to a running widget)",
    )
    music_widget.add_argument(
        "--overlay", action="store_true",
        help="start the player above windows instead of on the wallpaper",
    )
    music_widget.set_defaults(handler=_music_widget)

    fields = subparsers.add_parser(
        "fields",
        help="suggest text for the form field you click (nothing is filled automatically)",
    )
    fields.set_defaults(handler=_fields)

    goto = subparsers.add_parser(
        "goto",
        help="open a known folder (desktop, documents, downloads, pictures, music, videos, home)",
    )
    goto.add_argument("place", nargs="+")
    goto.set_defaults(handler=_goto)

    mail = subparsers.add_parser("gmail", help="your Gmail through Google's official API (read; drafts and sends via the orb card)")
    mail_sub = mail.add_subparsers(dest="gmail_command", required=True)
    mail_login = mail_sub.add_parser("login", help="connect your Gmail (opens Google's sign-in page)")
    mail_login.add_argument("--client-file", default="", help="the Desktop-app OAuth client JSON from Google Cloud")
    mail_sub.add_parser("logout", help="forget the saved Gmail login on this PC")
    mail_sub.add_parser("status", help="show whether Gmail is connected and to which account")
    mail_sub.add_parser("unread", help="say how many unread emails and from whom")
    mail_sub.add_parser("latest", help="read the newest email")
    mail_search = mail_sub.add_parser("search", help="search with Gmail's own query syntax")
    mail_search.add_argument("query", nargs="+")
    mail.set_defaults(handler=_gmail)

    duet = subparsers.add_parser("claude", help="hand work to Claude Code; after a usage limit, continue when it resets")
    duet_sub = duet.add_subparsers(dest="claude_command", required=True)
    duet_ask = duet_sub.add_parser("ask", help="run a prompt with headless Claude Code (claude -p)")
    duet_ask.add_argument("prompt", nargs="+")
    duet_ask.add_argument("--cwd", default="", help="folder Claude works in (default %%APPDATA%%\\xenon\\claude_work)")
    duet_ask.add_argument("--wait", action="store_true", help="if limited, stay open and continue after the reset")
    duet_sub.add_parser("jobs", help="list Claude jobs and when parked ones reset")
    duet_resume = duet_sub.add_parser("resume", help="say continue to due jobs now (or one job by id)")
    duet_resume.add_argument("job", nargs="?", default="")
    duet_wait = duet_sub.add_parser("wait", help="wait for one parked job's reset, then continue it")
    duet_wait.add_argument("job")
    duet_sub.add_parser("watch", help="keep checking: continue headless jobs as their limits reset")
    duet_sub.add_parser("check", help="read the Claude Desktop window once for a usage limit")
    duet_cancel = duet_sub.add_parser("cancel", help="stop waiting on a parked job")
    duet_cancel.add_argument("job")
    duet.set_defaults(handler=_claude)

    verify = subparsers.add_parser(
        "verify",
        help="touch the real microphone, speaker, ducking and UI Automation and report",
    )
    verify.add_argument("--speak", action="store_true", help="say one sentence through SAPI")
    verify.add_argument("--mic", action="store_true", help="open the microphone for one second")
    verify.add_argument("--duck", action="store_true", help="duck other apps for 1.5 s, then restore")
    verify.add_argument("--all", action="store_true", help="run every hardware check")
    verify.add_argument("--noise", action="store_true",
                        help="listen to the room for 15 s (stay quiet) and count false voice triggers")
    verify.add_argument("--latency", action="store_true",
                        help="Xenon speaks a sentence, the mic hears it: endpoint and speech-to-text time")
    verify.add_argument("--stt-bench", action="store_true",
                        help="speech-to-text accuracy on synthetic commands (clean, quiet, noisy); no mic needed")
    verify.set_defaults(handler=_verify)

    audio = subparsers.add_parser(
        "audio",
        help="choose the microphone Xenon listens to and the speaker it talks through",
    )
    audio.add_argument("--list", action="store_true", help="list input and output devices")
    audio.add_argument("--input", default=None, help="input device index or name fragment")
    audio.add_argument("--output", default=None, help="output device name fragment")
    audio.add_argument("--test", action="store_true", help="speak through the output and record the input")
    audio.add_argument("--settings", action="store_true", help="open the audio settings window")
    audio.set_defaults(handler=_audio)

    voice = subparsers.add_parser("voice", help="listen continuously and answer aloud")
    voice.add_argument("--mic", default=None, help="input device index or name (or set XENON_MIC_DEVICE)")
    voice.add_argument("--threshold", type=float, default=None, help="VAD energy threshold (or set XENON_VAD_THRESHOLD)")
    voice.add_argument("--silence-ms", type=int, default=None, help="silence before dispatch (default 350; or set XENON_SILENCE_MS)")
    voice.add_argument("--always", action="store_true", help="dispatch every sentence without a wake word (default)")
    voice.add_argument("--wake", action="store_true", help="require the wake word again")
    voice.add_argument("--list-mics", action="store_true", help="list input devices and exit")
    voice.add_argument("--list-voices", action="store_true", help="list the Kokoro and SAPI voices and exit")
    voice.add_argument("--say", default=None, help="speak this sentence with the current voice and exit")
    voice.add_argument("--voice", dest="tts_voice", default="", help="with --say: try another Kokoro voice")
    voice.set_defaults(handler=_voice)

    search = subparsers.add_parser("search", help="search the web (DuckDuckGo)")
    search.add_argument("query", nargs="+")
    search.set_defaults(handler=_search)

    bright = subparsers.add_parser(
        "brightness", help="set display brightness (DDC/CI monitors and laptop panels)"
    )
    bright.add_argument("level", help="list, min, max, up, down, toggle, restore or 0-100")
    bright.set_defaults(handler=_brightness)

    screens = subparsers.add_parser("screens", help="list companion screens (tablets) and what they report")
    screens.set_defaults(handler=_screens)

    show = subparsers.add_parser("show", help="show text, an image or a page on the companion screens")
    show.add_argument("text", nargs="*", help="text to show")
    show.add_argument("--image", help="image address (http/https)")
    show.add_argument("--url", help="page address (http/https)")
    show.add_argument("--title", help="small heading above it")
    show.add_argument("--seconds", type=float, default=15.0, help="how long to show it")
    show.add_argument("--clear", action="store_true", help="remove whatever is shown")
    show.set_defaults(handler=_show)

    spotify = subparsers.add_parser("spotify", help="connect Spotify for music control")
    spotify_commands = spotify.add_subparsers(dest="spotify_command", required=True)
    spotify_login = spotify_commands.add_parser("login", help="one-time browser login")
    spotify_login.add_argument("--client-id", help="your app's Client ID")
    spotify_login.set_defaults(handler=_spotify)
    spotify_commands.add_parser("status", help="show login and devices").set_defaults(handler=_spotify)
    spotify_commands.add_parser("logout", help="delete saved tokens").set_defaults(handler=_spotify)

    providers = subparsers.add_parser(
        "providers", help="show free model providers and the active one"
    )
    providers.set_defaults(handler=_providers)

    apps = subparsers.add_parser(
        "apps", help="list discovered apps or resolve one by name"
    )
    apps.add_argument("query", nargs="*")
    apps.add_argument(
        "--launch", action="store_true", help="launch the resolved app"
    )
    apps.set_defaults(handler=_apps)

    skills = subparsers.add_parser("skills", help="list or match Agent Skills")
    skill_commands = skills.add_subparsers(dest="skills_command", required=True)
    skill_list = skill_commands.add_parser("list", help="list skill metadata")
    skill_list.set_defaults(handler=_skills)
    skill_find = skill_commands.add_parser("find", help="match skills to a request")
    skill_find.add_argument("query", nargs="+")
    skill_find.set_defaults(handler=_skills)

    memory = subparsers.add_parser("memory", help="ingest and search local memory")
    memory_commands = memory.add_subparsers(dest="memory_command", required=True)

    ingest = memory_commands.add_parser("ingest", help="mirror a Markdown tree")
    ingest.add_argument("--kind", default="obsidian", help="source label, e.g. obsidian")
    ingest.add_argument("--root", required=True, help="folder to mirror")
    ingest.set_defaults(handler=_memory)

    search = memory_commands.add_parser("search", help="full-text search memory")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=5)
    search.set_defaults(handler=_memory)

    import_command = memory_commands.add_parser(
        "import", help="import a Claude or Codex export"
    )
    import_command.add_argument("--kind", required=True, help="claude or codex")
    import_command.add_argument("--path", default="", help="export file or folder")
    import_command.set_defaults(handler=_memory)

    notion = subparsers.add_parser("notion", help="sync a Notion page tree")
    notion_commands = notion.add_subparsers(dest="notion_command", required=True)
    notion_ingest = notion_commands.add_parser("ingest", help="read-only page sync")
    notion_ingest.add_argument("--page", default="", help="root page id or URL id")
    notion_ingest.set_defaults(handler=_notion)

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
