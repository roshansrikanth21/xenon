"""Claude duet: limit parsing, parked jobs, continue after reset, Desktop card.

No real Claude: a fake runner plays ``claude -p --output-format json``. The
Desktop continue runs the real ApprovalBroker and gate.py, so "nothing is
typed into Claude without a clicked card" is tested, not assumed.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from xenon import __main__ as cli
from xenon import claude_duet as duet
from xenon import intents
from xenon.approvals import ApprovalBroker, AuditLog, RateCaps

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 12, 3, 13, 0, tzinfo=IST)


def at(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST).timestamp()


class ParseTests(unittest.TestCase):
    def test_every_shape_claude_uses(self) -> None:
        cases = {
            "Claude AI usage limit reached|1796374800": 1796374800.0,
            "5-hour limit reached ∙ resets 3pm (Asia/Kolkata)": at(3, 15),
            "You've hit your limit · resets 3:30 PM": at(3, 15, 30),
            "Usage limit reached. Try again in 2h 13m": at(3, 15, 13),
            "You are out of free messages until 3:00 PM": at(3, 15),
            "Weekly limit reached ∙ resets Dec 8, 9am (Asia/Kolkata)": at(8, 9),
            "Weekly limit reached, resets Thu 9:00 AM": at(10, 9),     # today is Thu 13:00
            "5-hour limit reached ∙ resets 11am": at(4, 11),           # already past today
            "limit reached ∙ resets 1pm (UTC)": at(3, 18, 30),
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(duet.parse_limit(text, NOW).reset_at, want)

    def test_no_limit_no_answer(self) -> None:
        for text in ("hello", "the meeting resets at 3pm", ""):
            with self.subTest(text=text):
                self.assertIsNone(duet.parse_limit(text, NOW))

    def test_a_time_elsewhere_in_the_window_is_not_the_reset(self) -> None:
        limit = duet.parse_limit("standup at 10:30 AM\nlots of chat\nUsage limit reached", NOW)
        self.assertIsNotNone(limit)
        self.assertIsNone(limit.reset_at)
        self.assertEqual(limit.line, "Usage limit reached")


class FakeClaude:
    """Plays claude -p: answers from a script of (result, is_error) turns."""

    def __init__(self, *turns: str) -> None:
        self.turns = list(turns)
        self.calls: list[list[str]] = []

    def __call__(self, argv, cwd, cancel):
        self.calls.append(argv)
        text = self.turns.pop(0)
        limited = "limit" in text
        return (1 if limited else 0), json.dumps(
            {"type": "result", "is_error": limited, "result": text, "session_id": "sess-1"}), ""


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = duet.JobStore(self.dir / "jobs.json")
        env = mock.patch.dict(os.environ, {"XENON_CLAUDE_EXE": "claude", "XENON_UNDO_S": "0",
                                           "XENON_CLAUDE_CWD": str(self.dir / "work")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("XENON_CLAUDE_MODE", "XENON_OUTWARD", "XENON_CLAUDE_WATCH"):
            os.environ.pop(name, None)


class HeadlessTests(Base):
    def test_finished_answer_is_returned_and_stored(self) -> None:
        fake = FakeClaude("All tests pass.")
        job, message = duet.start("fix the tests", store=self.store, runner=fake, now=NOW)
        self.assertEqual(message, "All tests pass.")
        self.assertEqual((job.state, job.session_id), ("done", "sess-1"))
        argv = fake.calls[0]
        self.assertEqual(argv[-1], "fix the tests")
        self.assertIn("--permission-mode", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_bypass_mode_is_never_passed(self) -> None:
        with mock.patch.dict(os.environ, {"XENON_CLAUDE_MODE": "bypassPermissions"}):
            fake = FakeClaude("ok")
            duet.start("x" * 5, store=self.store, runner=fake, now=NOW)
        argv = fake.calls[0]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "default")

    def test_limit_parks_then_continue_resumes_the_same_session(self) -> None:
        fake = FakeClaude("5-hour limit reached ∙ resets 3pm (Asia/Kolkata)", "Done: refactor finished.")
        job, message = duet.start("refactor", store=self.store, runner=fake, now=NOW)
        self.assertIn("usage limit", message)
        self.assertEqual((job.state, job.reset_at), ("waiting", at(3, 15)))
        self.assertEqual(self.store.claim_due(at(3, 15)), [])                 # not before the margin
        due = self.store.claim_due(at(3, 15) + duet.RESET_MARGIN_S)
        self.assertEqual([j.id for j in due], [job.id])
        self.assertEqual(self.store.claim_due(at(3, 16)), [])                 # claimed once only
        reply = duet.resume(due[0], self.store, runner=fake, now=NOW)
        self.assertEqual(reply, "Done: refactor finished.")
        self.assertEqual(fake.calls[1][-3:], ["--resume", "sess-1", "continue"])
        self.assertEqual(self.store.get(job.id).state, "done")

    def test_limited_again_parks_again_then_gives_up(self) -> None:
        fake = FakeClaude(*["usage limit reached, try again in 1h"] * (duet.MAX_ATTEMPTS + 1))
        job, _ = duet.start("big job", store=self.store, runner=fake, now=NOW)
        for _ in range(duet.MAX_ATTEMPTS):
            job = self.store.get(job.id)
            duet.resume(job, self.store, runner=fake, now=NOW)
        self.assertEqual(self.store.get(job.id).state, "failed")

    def test_unreadable_reset_retries_after_half_an_hour(self) -> None:
        job, message = duet.start("x" * 5, store=self.store, runner=FakeClaude("usage limit reached"), now=NOW)
        self.assertIn("30 minutes", message)
        stored = self.store.get(job.id)
        self.assertFalse(stored.due(stored.updated + 60))
        self.assertTrue(stored.due(stored.updated + duet.UNKNOWN_RESET_RETRY_S))

    def test_orb_ask_task(self) -> None:
        fake = FakeClaude("Here is the summary.")
        body = cli._claude_ask_task("summarise the repo", Tools(), store=self.store, runner=fake,
                                    agent_check=lambda: (True, ""))
        self.assertEqual(body(FakeTask()), "Here is the summary.")


class FakeTask:
    task_id = "t1"

    def __init__(self) -> None:
        self.cancel = threading.Event()

    def progress(self, *_a, **_k) -> None:
        pass

    def check(self) -> None:
        pass


class Tools:
    def __init__(self, decision: str = "approve", undo_ok: bool = True, on_card=None) -> None:
        clock = lambda: 1000.0  # noqa: E731
        self.caps = RateCaps(clock=clock)
        self.cards = []

        def present(pending) -> None:
            self.cards.append(pending)
            if on_card:
                on_card(pending)
            self.broker.resolve(pending.action_id, decision)

        self.broker = ApprovalBroker(presenter=present, clock=clock, caps=self.caps, audit=AuditLog(None, clock=clock))
        self.undo = lambda label, seconds, cancel: undo_ok


class FakeTyper:
    def __init__(self) -> None:
        self.typed: list[int] = []

    def send_continue(self, window) -> str:
        self.typed.append(window.handle)
        return "typed"


WINDOW = duet.ClaudeWindow(42, "Claude", "claude")


class DesktopTests(Base):
    def park(self):
        reader = lambda w: ("Chat...\n5-hour limit reached ∙ resets 3pm (Asia/Kolkata)", "ocr")  # noqa: E731
        return duet.check_desktop(self.store, windows=[WINDOW], reader=reader, now=NOW)

    def test_window_read_parks_one_desktop_job(self) -> None:
        job, message = self.park()
        self.assertIn("limited (ocr)", message)
        self.assertEqual((job.mode, job.reset_at), ("desktop", at(3, 15)))
        again, _ = self.park()
        self.assertEqual(again.id, job.id)
        self.assertEqual(len(self.store.load()), 1)

    def test_no_window_no_job(self) -> None:
        self.assertEqual(duet.check_desktop(self.store, windows=[])[0], None)

    def test_ocr_reads_when_uia_has_only_the_title(self) -> None:
        text, how = duet.read_window_text(WINDOW, uia=lambda h: "Claude\nMinimize", ocr=lambda h: "usage limit reached")
        self.assertEqual((text, how), ("usage limit reached", "ocr"))

    def run_resume(self, tools, windows=lambda: [WINDOW]):
        job, _ = self.park()
        typer = FakeTyper()
        body = cli._claude_resume_task(job.id, tools, store=self.store, typer=typer, windows=windows)
        return job, typer, body(FakeTask())

    def test_approved_card_types_continue_once(self) -> None:
        tools = Tools()
        job, typer, reply = self.run_resume(tools)
        self.assertEqual(reply, "Told Claude to continue.")
        self.assertEqual(typer.typed, [42])
        card = tools.cards[0]
        self.assertEqual(card.kind, "claude_continue")
        self.assertFalse(card.voice_ok)
        self.assertEqual(self.store.get(job.id).state, "done")
        # the same banner still on screen afterwards is not a new limit
        self.assertIsNone(self.park()[0])

    def test_denied_card_types_nothing(self) -> None:
        job, typer, reply = self.run_resume(Tools(decision="deny"))
        self.assertEqual(typer.typed, [])
        self.assertIn("won't type", reply)

    def test_undo_types_nothing(self) -> None:
        _job, typer, reply = self.run_resume(Tools(undo_ok=False))
        self.assertEqual(typer.typed, [])
        self.assertIn("Undone", reply)

    def test_window_closed_after_the_card_is_refused(self) -> None:
        state = {"calls": 0}

        def windows():
            state["calls"] += 1
            return [WINDOW] if state["calls"] == 1 else [duet.ClaudeWindow(99, "Claude", "claude")]

        _job, typer, reply = self.run_resume(Tools(), windows=windows)
        self.assertEqual(typer.typed, [])
        self.assertIn("nothing was sent", reply)

    def test_outward_switch_off_types_nothing(self) -> None:
        with mock.patch.dict(os.environ, {"XENON_OUTWARD": "off"}):
            _job, typer, _reply = self.run_resume(Tools())
        self.assertEqual(typer.typed, [])


class RoutingTests(Base):
    def test_ask_phrases(self) -> None:
        self.assertEqual(duet.parse_ask("ask claude to refactor the tests"), "refactor the tests")
        self.assertEqual(duet.parse_ask("please ask claude: why is CI red?"), "why is CI red?")
        for text in ("open claude", "get claude open", "ask claude", "what is claude"):
            with self.subTest(text=text):
                self.assertIsNone(duet.parse_ask(text))
        self.assertEqual(intents.parse("ask claude why CI is red?").kind, "do")

    def test_only_the_scheduler_can_resume(self) -> None:
        with mock.patch.object(cli, "_claude_resume_task", return_value="R") as resume, \
                mock.patch.object(cli, "_desktop_task", return_value="D"):
            self.assertEqual(cli._make_orb_task("claude resume 0123abcd", "duet", Tools(), None), "R")
            self.assertEqual(cli._make_orb_task("claude resume 0123abcd", "typed", Tools(), None), "D")
        self.assertEqual(resume.call_count, 1)

    def test_cli_path_points_to_the_orb(self) -> None:
        self.assertIn("orb", cli._voice_fast_reply("ask claude to fix the build"))

    def test_scheduler_hands_due_jobs_over(self) -> None:
        job, _ = duet.start("x" * 5, store=self.store, runner=FakeClaude("usage limit reached|1700000000"), now=NOW)
        seen = []
        sched = duet.Scheduler(on_due=seen.append, store=self.store, clock=lambda: 1700000000 + 600,
                               desktop_check=lambda: seen.append("desktop"))
        with mock.patch.dict(os.environ, {"XENON_CLAUDE_WATCH": "off"}):
            sched.tick()
        self.assertEqual([j.id for j in seen], [job.id])
        self.assertEqual(self.store.get(job.id).state, "resuming")


if __name__ == "__main__":
    unittest.main()
