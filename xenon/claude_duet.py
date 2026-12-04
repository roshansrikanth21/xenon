"""Claude duet: Xenon hands work to Claude and picks it up again after a limit.

Two ways in:

* Headless (default): ``claude -p --output-format json`` in a working folder.
  Xenon keeps the session id. When Claude answers with a usage-limit message,
  Xenon reads the reset time from that text, parks the job in
  ``%APPDATA%\\xenon\\claude_jobs.json`` and, once the limit has reset, runs
  ``claude -p --resume <session> "continue"``. This is his own Claude session
  doing work he asked for, so it needs no card.
* Claude Desktop: Xenon reads the Claude window (UI Automation text first,
  Windows OCR of the window as the fallback), spots "limit reached ... resets
  3 PM", and when that time has passed asks on a card before it types
  "continue" + Enter into the app (claude.exe is a comms surface: anything
  typed there leaves the PC). The typing happens only in ``gate.py``.

Never passes ``--dangerously-skip-permissions`` or ``bypassPermissions``. The
text read from the Claude window stays on this PC; only the matched limit line
is kept in the job file.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Callable

# Wait this long past the stated reset before trying: clocks differ and the
# limit lifts on the server's minute, not ours.
RESET_MARGIN_S = 90.0
# A limit message with no readable time: look again after this long.
UNKNOWN_RESET_RETRY_S = 30 * 60.0
MAX_ATTEMPTS = 6
STALE_RESUME_S = 3600.0
CONTINUE_PROMPT = "continue"
ALLOWED_MODES = frozenset({"default", "acceptEdits", "plan"})

# ------------------------------------------------------------------ parsing --

_LIMIT_WORDS = re.compile(
    r"(?i)(usage limit|rate limit|limit reached|hit your (?:usage )?limit|reached your (?:usage )?limit|"
    r"out of (?:free )?messages|message limit|5-hour limit|weekly limit|session limit|"
    r"limit will reset|limit resets|you've hit|too many messages)"
)
_EPOCH = re.compile(r"(?i)limit reached\|(\d{10})(?:\d{3})?\b")
_IN = re.compile(
    r"(?i)\b(?:try again|resets?|available again|come back)\s+in\s+"
    r"(?:(\d+)\s*(?:h|hr|hrs|hours?))?\s*(?:(\d+)\s*(?:m|min|mins|minutes?))?"
)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_DAYS = {d: i for i, d in enumerate(["mon", "tue", "wed", "thu", "fri", "sat", "sun"])}
_AT = re.compile(
    r"(?i)\b(?:resets?|reset(?:s)? at|until|after|available again at|again at|back at|at)\s+"
    r"(?:on\s+)?"
    r"(?:(?P<wday>mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?"
    r"(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<mday>\d{1,2})(?:st|nd|rd|th)?,?\s+)?"
    r"(?:at\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ampm>[ap]\.?m\.?)?"
    r"(?:\s*\((?P<tz>[A-Za-z_]+(?:/[A-Za-z_+-]+)*)\))?"
)
# zoneinfo needs the tzdata package on Windows; these cover the zones Claude
# prints for him without it. Anything else falls back to this PC's local zone.
_FIXED_ZONES = {
    "asia/kolkata": timedelta(hours=5, minutes=30), "asia/calcutta": timedelta(hours=5, minutes=30),
    "ist": timedelta(hours=5, minutes=30), "utc": timedelta(0), "etc/utc": timedelta(0), "gmt": timedelta(0),
}


@dataclass(frozen=True)
class Limit:
    """Claude said no for now. ``reset_at`` is epoch seconds, None if unreadable."""

    reset_at: float | None
    line: str


def _zone(name: str | None) -> tzinfo | None:
    if not name:
        return None
    fixed = _FIXED_ZONES.get(name.lower())
    if fixed is not None:
        return timezone(fixed, name)
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return None


def _limit_region(text: str) -> str:
    """The lines that carry the limit message and the line after each: a long
    window read must not take a time from the conversation above it."""
    lines = text.splitlines() or [text]
    keep: list[str] = []
    for i, line in enumerate(lines):
        if _LIMIT_WORDS.search(line) or _EPOCH.search(line):
            keep.extend(lines[i:i + 2])
    return "\n".join(keep) or text


def _limit_line(text: str) -> str:
    for line in text.splitlines():
        if _LIMIT_WORDS.search(line) or _EPOCH.search(line):
            return " ".join(line.split())[:200]
    return " ".join(text.split())[:200]


def parse_limit(text: str, now: datetime | None = None) -> Limit | None:
    """Find a usage-limit message and the time it lifts, or None.

    Reads every shape Claude has used: ``Claude AI usage limit reached|<epoch>``,
    ``5-hour limit reached ∙ resets 3pm (Asia/Kolkata)``, ``resets at 3:30 PM``,
    ``resets Dec 8, 9am``, ``try again in 2h 13m`` and claude.ai's
    ``out of free messages until 3:00 PM``.
    """
    if not text or not (_LIMIT_WORDS.search(text) or _EPOCH.search(text)):
        return None
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    line = _limit_line(text)
    text = _limit_region(text)
    epoch = _EPOCH.search(text)
    if epoch:
        return Limit(float(epoch.group(1)), line)
    rel = _IN.search(text)
    if rel and (rel.group(1) or rel.group(2)):
        delta = timedelta(hours=int(rel.group(1) or 0), minutes=int(rel.group(2) or 0))
        return Limit((now + delta).timestamp(), line)
    for match in _AT.finditer(text):
        hour = int(match.group("hour"))
        minute = int(match.group("min") or 0)
        ampm = (match.group("ampm") or "").replace(".", "").lower()
        if not ampm and match.group("min") is None and not match.group("tz"):
            continue  # a bare number ("at 5") is not a time
        if hour > 23 or minute > 59 or (ampm and not 1 <= hour <= 12):
            continue
        if ampm == "pm" and hour != 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        zone = _zone(match.group("tz")) or now.tzinfo
        local_now = now.astimezone(zone)
        if match.group("mon"):
            month, day = _MONTHS[match.group("mon").lower()[:3]], int(match.group("mday"))
            try:
                when = local_now.replace(month=month, day=day, hour=hour, minute=minute, second=0, microsecond=0)
            except ValueError:
                continue
            if when < local_now - timedelta(days=1):
                when = when.replace(year=when.year + 1)
        else:
            when = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if match.group("wday"):
                ahead = (_DAYS[match.group("wday").lower()[:3]] - local_now.weekday()) % 7
                when += timedelta(days=ahead)
            if when <= local_now:
                when += timedelta(days=7 if match.group("wday") else 1)
        return Limit(when.timestamp(), line)
    return Limit(None, line)


def describe_reset(reset_at: float | None, now: float | None = None) -> str:
    if reset_at is None:
        return "I couldn't read when it resets; I'll look again in 30 minutes"
    now = time.time() if now is None else now
    when = datetime.fromtimestamp(reset_at).astimezone()
    left = max(0, int(reset_at - now))
    hours, minutes = left // 3600, (left % 3600) // 60
    span = f"{hours}h {minutes}m" if hours else f"{minutes}m"
    day = "" if when.date() == datetime.fromtimestamp(now).date() else when.strftime("%a ")
    return f"resets {day}{when.strftime('%I:%M %p').lstrip('0')} (in {span})"


# ---------------------------------------------------------------- the runner --


@dataclass(frozen=True)
class Reply:
    ok: bool
    text: str
    session_id: str = ""
    limit: Limit | None = None


class ClaudeUnavailable(Exception):
    pass


def claude_command() -> str:
    found = os.environ.get("XENON_CLAUDE_EXE", "").strip() or shutil.which("claude")
    if not found:
        raise ClaudeUnavailable("the claude command was not found (install Claude Code, then run `claude` once to sign in)")
    return found


def permission_mode() -> str:
    mode = os.environ.get("XENON_CLAUDE_MODE", "").strip() or "default"
    if mode not in ALLOWED_MODES:
        # bypassPermissions / dontAsk would let Claude act with no prompt at all.
        return "default"
    return mode


Runner = Callable[[list[str], str, threading.Event | None], tuple[int, str, str]]


def _subprocess_runner(argv: list[str], cwd: str, cancel: threading.Event | None) -> tuple[int, str, str]:
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                            creationflags=flags)
    timeout = float(os.environ.get("XENON_CLAUDE_TIMEOUT_S", "1800"))
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=1.0)
            return proc.returncode, out, err
        except subprocess.TimeoutExpired:
            if (cancel is not None and cancel.is_set()) or time.monotonic() > deadline:
                proc.kill()
                out, err = proc.communicate()
                return -1, out, (err or "") + ("\ncancelled" if cancel is not None and cancel.is_set() else "\ntimed out")


def ask(prompt: str, cwd: str, session_id: str = "", runner: Runner | None = None,
        cancel: threading.Event | None = None, now: datetime | None = None) -> Reply:
    """One headless Claude turn. ``session_id`` resumes that conversation."""
    argv = [claude_command(), "-p", "--output-format", "json", "--permission-mode", permission_mode()]
    if session_id:
        argv += ["--resume", session_id]
    argv.append(prompt)
    code, out, err = (runner or _subprocess_runner)(argv, cwd, cancel)
    data: dict = {}
    for chunk in reversed((out or "").strip().splitlines()):
        try:
            data = json.loads(chunk)
            break
        except ValueError:
            continue
    if not data and (out or "").strip().startswith("{"):
        try:
            data = json.loads(out)
        except ValueError:
            data = {}
    text = str(data.get("result") or "").strip() or (out or "").strip() or (err or "").strip()
    sid = str(data.get("session_id") or session_id or "")
    limit = parse_limit(text, now) or parse_limit(err or "", now)
    if limit is None and data.get("is_error") and str(data.get("subtype", "")).lower() in {"rate_limit", "usage_limit"}:
        limit = Limit(None, text[:200])
    if limit is not None:
        return Reply(False, text, sid, limit)
    ok = code == 0 and not data.get("is_error")
    return Reply(ok, text or ("Claude finished with no text" if ok else f"claude exited {code}"), sid)


# ------------------------------------------------------------------ the jobs --


def default_jobs_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "xenon" / "claude_jobs.json"


def default_workdir() -> Path:
    custom = os.environ.get("XENON_CLAUDE_CWD", "").strip()
    if custom:
        return Path(custom).expanduser()
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "xenon" / "claude_work"


@dataclass
class Job:
    id: str
    prompt: str
    cwd: str
    mode: str = "headless"         # headless | desktop
    state: str = "running"         # running | waiting | resuming | done | failed
    session_id: str = ""
    reset_at: float | None = None
    limit_line: str = ""
    attempts: int = 0
    result: str = ""
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    def due(self, now: float) -> bool:
        if self.state == "resuming":
            # Handed to a task that never reported back (orb closed, task
            # cancelled): pick it up again after an hour.
            return now >= self.updated + STALE_RESUME_S
        if self.state != "waiting":
            return False
        if self.reset_at is None:
            return now >= self.updated + UNKNOWN_RESET_RETRY_S
        return now >= self.reset_at + RESET_MARGIN_S


class JobStore:
    """The parked jobs, one JSON file, written atomically under a lock."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_jobs_path()
        self._lock = threading.Lock()

    def load(self) -> list[Job]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        known = set(Job.__dataclass_fields__)
        return [Job(**{k: v for k, v in item.items() if k in known}) for item in raw if isinstance(item, dict)]

    def _save(self, jobs: list[Job]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(j) for j in jobs[-200:]], indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def put(self, job: Job) -> Job:
        with self._lock:
            jobs = [j for j in self.load() if j.id != job.id]
            job.updated = time.time()
            jobs.append(job)
            self._save(jobs)
        return job

    def get(self, job_id: str) -> Job | None:
        return next((j for j in self.load() if j.id == job_id), None)

    def claim_due(self, now: float | None = None) -> list[Job]:
        """Due jobs, marked "resuming" in the same write so two loops never
        both continue one job."""
        now = time.time() if now is None else now
        with self._lock:
            jobs = self.load()
            due = [j for j in jobs if j.due(now)]
            for job in due:
                job.state, job.updated = "resuming", now
            if due:
                self._save(jobs)
        return due

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job.state in {"done", "failed"}:
            return False
        job.state, job.result = "failed", "cancelled by you"
        self.put(job)
        return True


def _park(store: JobStore, job: Job, reply: Reply) -> str:
    job.attempts += 1
    job.session_id = reply.session_id or job.session_id
    job.limit_line = reply.limit.line if reply.limit else ""
    if job.attempts > MAX_ATTEMPTS:
        job.state, job.result = "failed", f"still limited after {MAX_ATTEMPTS} tries: {job.limit_line}"
        store.put(job)
        return f"Claude is still limited after {MAX_ATTEMPTS} tries; I stopped. Job {job.id}."
    job.state = "waiting"
    job.reset_at = reply.limit.reset_at if reply.limit else None
    store.put(job)
    return f"Claude hit its usage limit; {describe_reset(job.reset_at)}. I'll say continue then (job {job.id})."


def start(prompt: str, cwd: str | None = None, store: JobStore | None = None, runner: Runner | None = None,
          cancel: threading.Event | None = None, now: datetime | None = None) -> tuple[Job, str]:
    """Delegate ``prompt``. Returns the job and what to tell him."""
    store = store or JobStore()
    folder = Path(cwd).expanduser() if cwd else default_workdir()
    folder.mkdir(parents=True, exist_ok=True)
    job = store.put(Job(id=uuid.uuid4().hex[:8], prompt=prompt, cwd=str(folder)))
    try:
        reply = ask(prompt, str(folder), runner=runner, cancel=cancel, now=now)
    except ClaudeUnavailable as error:
        job.state, job.result = "failed", str(error)
        store.put(job)
        return job, f"I can't reach Claude: {error}."
    return job, _settle(store, job, reply)


def _settle(store: JobStore, job: Job, reply: Reply) -> str:
    if reply.limit is not None:
        return _park(store, job, reply)
    job.session_id = reply.session_id or job.session_id
    job.state = "done" if reply.ok else "failed"
    job.result = reply.text[:4000]
    store.put(job)
    return reply.text if reply.ok else f"Claude didn't finish: {reply.text[:400]}"


def resume(job: Job, store: JobStore | None = None, runner: Runner | None = None,
           cancel: threading.Event | None = None, now: datetime | None = None) -> str:
    """Say "continue" to a parked headless job's own session."""
    store = store or JobStore()
    if not job.session_id:
        # Claude never got far enough to open a session: ask the whole thing again.
        reply = ask(job.prompt, job.cwd, runner=runner, cancel=cancel, now=now)
    else:
        reply = ask(CONTINUE_PROMPT, job.cwd, session_id=job.session_id, runner=runner, cancel=cancel, now=now)
    return _settle(store, job, reply)


def park_desktop(limit: Limit, store: JobStore | None = None) -> Job | None:
    """Record that the Claude Desktop window is waiting on a limit (one open
    desktop job at a time: a later read only refreshes the reset time)."""
    store = store or JobStore()
    jobs = store.load()
    finished = [j for j in jobs if j.mode == "desktop" and j.state == "done"]
    if finished and finished[-1].limit_line == limit.line and time.time() - finished[-1].updated < 6 * 3600:
        return None  # the banner we already answered, still in the window's history
    open_jobs = [j for j in jobs if j.mode == "desktop" and j.state in {"waiting", "resuming"}]
    job = open_jobs[-1] if open_jobs else Job(id=uuid.uuid4().hex[:8], prompt=CONTINUE_PROMPT, cwd="", mode="desktop")
    if job.state == "resuming":
        return job
    job.state, job.reset_at, job.limit_line = "waiting", limit.reset_at, limit.line
    return store.put(job)


# ------------------------------------------------------------- Claude Desktop --


@dataclass(frozen=True)
class ClaudeWindow:
    handle: int
    title: str
    process: str


def find_windows(enum: Callable[[], list[tuple[int, str, str]]] | None = None) -> list[ClaudeWindow]:
    """Visible top-level windows of the Claude Desktop app (claude.exe)."""
    rows = enum() if enum is not None else _enum_visible()
    return [ClaudeWindow(h, t, p) for h, t, p in rows if p.lower() in {"claude", "claude.exe"} and t.strip()]


def _enum_visible() -> list[tuple[int, str, str]]:
    import ctypes
    from ctypes import wintypes

    from xenon.windows import Win32Backend

    backend = Win32Backend()
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.IsIconic.argtypes = [wintypes.HWND]
    found: list[tuple[int, str, str]] = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _lparam):
        try:
            if user.IsWindowVisible(hwnd):
                title = backend.title(hwnd)
                if title:
                    found.append((int(hwnd), title, backend.process_name(backend.process_id(hwnd))))
        except Exception:
            pass
        return True

    user.EnumWindows(proto(visit), 0)
    return found


def read_window_text(window: ClaudeWindow, uia: Callable[[int], str] | None = None,
                     ocr: Callable[[int], str] | None = None) -> tuple[str, str]:
    """(text, how): UI Automation first (works behind other windows); when it
    shows no limit message, OCR of the window's pixels. Electron often hands
    UI Automation only the title bar, so OCR is the usual reader."""
    try:
        text = (uia or _uia_text)(window.handle)
    except Exception:
        text = ""
    if _LIMIT_WORDS.search(text):
        return text, "uia"
    try:
        seen = (ocr or _ocr_text)(window.handle)
    except Exception:
        seen = ""
    if seen.strip():
        return seen, "ocr"
    return text, "uia" if text.strip() else "none"


def _uia_text(handle: int) -> str:
    from xenon.windows import UiaControlReader

    controls = UiaControlReader(max_depth=24).read(handle, 400)
    return "\n".join(f"{c.name} {'' if c.is_password else (c.value or '')}".strip() for c in controls)


def _ocr_text(handle: int) -> str:
    import io

    from xenon.ocr import WindowsOcr
    from xenon.windows import MssGrabber, Win32Backend

    region = Win32Backend().window_rect(handle)
    if region is None:
        return ""  # minimised: nothing on screen to read
    image = MssGrabber().grab(region)
    with io.BytesIO() as buffer:
        image.save(buffer, format="PNG")
        return WindowsOcr()._run(buffer.getvalue())


def check_desktop(store: JobStore | None = None, windows: list[ClaudeWindow] | None = None,
                  reader: Callable[[ClaudeWindow], tuple[str, str]] | None = None,
                  now: datetime | None = None) -> tuple[Job | None, str]:
    """Look at Claude Desktop once. Parks a desktop job if it shows a limit."""
    try:
        found = windows if windows is not None else find_windows()
    except Exception as error:
        return None, f"couldn't list windows: {error}"
    if not found:
        return None, "Claude Desktop isn't open."
    for window in found:
        text, how = (reader or read_window_text)(window)
        limit = parse_limit(text, now)
        if limit is not None:
            job = park_desktop(limit, store)
            if job is None:
                return None, "Claude Desktop still shows the limit you already continued past."
            return job, f"Claude Desktop is limited ({how}): {describe_reset(limit.reset_at)}."
    return None, "Claude Desktop shows no usage limit."


class DesktopTyper:
    """Focuses the Claude window and types the continue prompt. Only
    ``gate.claude_desktop_executor`` calls ``send_continue``."""

    def __init__(self, keys: Callable[[str], None] | None = None, focus: Callable[[int], int] | None = None) -> None:
        self._keys = keys
        self._focus = focus

    def live_digest(self, job: Job) -> str:
        windows = find_windows()
        if not windows:
            raise LookupError("Claude Desktop is not open")
        return desktop_digest(job, windows[0])

    def send_continue(self, window: ClaudeWindow) -> str:
        focus = self._focus or _focus_window
        landed = focus(window.handle)
        if landed != window.handle:
            raise RuntimeError("Claude did not come to the front; nothing was typed")
        if self._keys is not None:
            self._keys(CONTINUE_PROMPT)
        else:
            from pywinauto.keyboard import send_keys

            send_keys(CONTINUE_PROMPT, with_spaces=True, pause=0.02)
            send_keys("{ENTER}")
        return f"typed {CONTINUE_PROMPT!r} + Enter into {window.title}"


def _focus_window(handle: int) -> int:
    import ctypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    if user.IsIconic(handle):
        user.ShowWindow(handle, 9)  # SW_RESTORE
    user.SetForegroundWindow(handle)
    time.sleep(0.4)
    return int(user.GetForegroundWindow() or 0)


def desktop_digest(job: Job, window: ClaudeWindow) -> str:
    from xenon.approvals import canonical_digest

    return canonical_digest("claude_continue", {
        "job": job.id, "process": window.process.lower(), "handle": window.handle, "text": CONTINUE_PROMPT,
    })


# --------------------------------------------------------------- scheduling --


ASK_RE = re.compile(
    r"(?i)^(?:hey\s+)?(?:xenon,?\s+)?(?:please\s+)?"
    r"(?:(?:ask|tell)\s+claude\s*(?:to\s+|for\s+|about\s+|:\s*|,\s*|\s)|(?:get|have)\s+claude\s+to\s+)(?P<prompt>.+)$"
)


def parse_ask(text: str) -> str | None:
    """"ask claude to refactor the tests" -> "refactor the tests"."""
    match = ASK_RE.match((text or "").strip())
    if match is None:
        return None
    prompt = match.group("prompt").strip().rstrip(".")
    return prompt if len(prompt) >= 3 else None


def watch_interval_s() -> float:
    try:
        return max(30.0, float(os.environ.get("XENON_CLAUDE_WATCH_S", "60")))
    except ValueError:
        return 60.0


def desktop_watch_enabled() -> bool:
    return os.environ.get("XENON_CLAUDE_WATCH", "").strip().lower() not in {"0", "off", "false", "no"}


class Scheduler:
    """A daemon thread: every minute it hands due jobs to ``on_due(job)``; every
    five minutes, if Claude Desktop is open, it reads it for a limit."""

    def __init__(self, on_due: Callable[[Job], None], store: JobStore | None = None,
                 desktop_every_s: float = 300.0, clock: Callable[[], float] = time.time,
                 desktop_check: Callable[[], object] | None = None) -> None:
        self.on_due = on_due
        self.store = store or JobStore()
        self.desktop_every_s = desktop_every_s
        self.clock = clock
        self.desktop_check = desktop_check or (lambda: check_desktop(self.store))
        self._stop = threading.Event()
        self._last_desktop = 0.0
        self._thread: threading.Thread | None = None

    def tick(self) -> list[Job]:
        now = self.clock()
        if desktop_watch_enabled() and now - self._last_desktop >= self.desktop_every_s:
            self._last_desktop = now
            try:
                self.desktop_check()
            except Exception:
                pass
        due = self.store.claim_due(now)
        for job in due:
            try:
                self.on_due(job)
            except Exception as error:
                job.state, job.result = "waiting", f"couldn't resume: {error}"
                self.store.put(job)
        return due

    def start(self) -> None:
        if self._thread is not None:
            return

        def loop() -> None:
            while not self._stop.wait(watch_interval_s()):
                self.tick()

        self._thread = threading.Thread(target=loop, name="claude-duet", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
