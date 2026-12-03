"""The real-hardware verifier: honest PASS/FAIL/SKIP, no fake adapters here."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from xenon import verify


class ReportTests(unittest.TestCase):
    def test_all_pass_exits_zero(self) -> None:
        checks = [verify.Check("one", verify.PASS, "ok"), verify.Check("two", verify.SKIP, "later")]
        self.assertEqual(verify.report(checks), 0)

    def test_any_failure_exits_one(self) -> None:
        checks = [verify.Check("one", verify.PASS, "ok"), verify.Check("two", verify.FAIL, "broken")]
        self.assertEqual(verify.report(checks), 1)

    def test_lines_carry_the_status_and_name(self) -> None:
        line = verify.Check("mic", verify.PASS, "2 devices").line()
        self.assertIn("PASS", line)
        self.assertIn("mic", line)
        self.assertIn("2 devices", line)


class PlatformTests(unittest.TestCase):
    def test_non_windows_is_reported_as_failed(self) -> None:
        with mock.patch.object(verify.sys, "platform", "linux"):
            self.assertEqual(verify.check_platform().status, verify.FAIL)

    def test_windows_is_a_pass(self) -> None:
        with mock.patch.object(verify.sys, "platform", "win32"):
            self.assertEqual(verify.check_platform().status, verify.PASS)


class ProfileTests(unittest.TestCase):
    def test_a_missing_profile_is_skipped_not_failed(self) -> None:
        with tempfile.TemporaryDirectory() as appdata:
            with mock.patch.dict(os.environ, {"APPDATA": appdata}):
                self.assertEqual(verify.check_profile().status, verify.SKIP)

    def test_an_existing_profile_is_found(self) -> None:
        with tempfile.TemporaryDirectory() as appdata:
            folder = os.path.join(appdata, "xenon")
            os.makedirs(folder)
            open(os.path.join(folder, "profile.json"), "w", encoding="utf-8").write("{}")
            with mock.patch.dict(os.environ, {"APPDATA": appdata}):
                check = verify.check_profile()
            self.assertEqual(check.status, verify.PASS)
            self.assertIn("profile.json", check.detail)


class DuckTests(unittest.TestCase):
    def test_without_pycaw_the_check_is_skipped(self) -> None:
        from xenon.duck import NullDucker

        with mock.patch("xenon.duck.make_ducker", return_value=NullDucker()):
            self.assertEqual(verify.check_ducker().status, verify.SKIP)

    def test_read_only_does_not_touch_volume(self) -> None:
        class FakeDucker:
            ducked = False

            def __init__(self):
                self.calls = []

            def duck(self, to=0.15):
                self.calls.append(("duck", to))
                return 2

            def restore(self):
                self.calls.append(("restore",))

        ducker = FakeDucker()
        with mock.patch("xenon.duck.make_ducker", return_value=ducker):
            check = verify.check_ducker(duck=False)
        self.assertEqual(check.status, verify.PASS)
        self.assertEqual(ducker.calls, [])

    def test_exercise_ducks_and_restores(self) -> None:
        class FakeDucker:
            ducked = False

            def __init__(self):
                self.calls = []

            def duck(self, to=0.15):
                self.calls.append("duck")
                return 3

            def restore(self):
                self.calls.append("restore")

        ducker = FakeDucker()
        with mock.patch("xenon.duck.make_ducker", return_value=ducker):
            check = verify.check_ducker(duck=True, seconds=0.2)
        self.assertEqual(check.status, verify.PASS)
        self.assertIn("3 app session", check.detail)
        self.assertEqual(ducker.calls, ["duck", "restore"])


class RunTests(unittest.TestCase):
    def test_run_returns_one_result_per_check(self) -> None:
        with mock.patch.multiple(
            verify,
            check_platform=mock.Mock(return_value=verify.Check("p", verify.PASS, "")),
            check_voice_deps=mock.Mock(return_value=verify.Check("v", verify.PASS, "")),
            check_sapi=mock.Mock(return_value=verify.Check("s", verify.PASS, "")),
            check_microphone=mock.Mock(return_value=verify.Check("m", verify.PASS, "")),
            check_ducker=mock.Mock(return_value=verify.Check("d", verify.PASS, "")),
            check_uia=mock.Mock(return_value=verify.Check("u", verify.PASS, "")),
            check_profile=mock.Mock(return_value=verify.Check("f", verify.PASS, "")),
        ):
            checks = verify.run()
        self.assertEqual(len(checks), 7)
        self.assertTrue(all(check.status == verify.PASS for check in checks))


class FakeClock:
    """Each read advances 30 ms, like one microphone frame."""
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 0.03
        return self.t


class ScriptedMic:
    """Plays a level script: (level, frames) pairs, then silence."""
    sample_rate = 16000

    def __init__(self, script, clock=None) -> None:
        self.frames = [lv for lv, n in script for _ in range(n)]
        self.closed = False

    def read_frame(self):
        level = self.frames.pop(0) if self.frames else self.tail
        return [level, -level] * 240

    tail = 0.001

    def close(self) -> None:
        self.closed = True


class NoiseTests(unittest.TestCase):
    def test_a_quiet_room_has_no_false_triggers(self) -> None:
        mic = ScriptedMic([(0.002, 600)])
        check = verify.check_noise(seconds=5, source=mic, clock=FakeClock())
        self.assertEqual(check.status, verify.PASS, check.detail)
        self.assertIn("0 false utterance", check.detail)
        self.assertTrue(mic.closed)

    def test_a_dead_microphone_is_not_a_quiet_room(self) -> None:
        mic = ScriptedMic([]); mic.tail = 0.0
        check = verify.check_noise(seconds=3, source=mic, clock=FakeClock())
        self.assertEqual(check.status, verify.FAIL)
        self.assertIn("pure silence", check.detail)

    def test_a_loud_bang_in_silence_is_reported(self) -> None:
        mic = ScriptedMic([(0.002, 60), (0.3, 15), (0.002, 200)])
        check = verify.check_noise(seconds=5, source=mic, clock=FakeClock())
        self.assertEqual(check.status, verify.FAIL)
        self.assertIn("XENON_VAD_THRESHOLD", check.detail)


class LatencyTests(unittest.TestCase):
    def test_reports_endpoint_and_stt_time_when_the_mic_hears_the_sentence(self) -> None:
        clock = FakeClock()
        mic = ScriptedMic([(0.002, 12), (0.2, 60), (0.002, 40)])

        class Speaker:
            def speak(self, text):
                self.text = text

        class Transcriber:
            def warmup(self):
                pass

            def transcribe(self, pcm, rate):
                self.pcm = pcm
                return verify.LATENCY_PHRASE

        stt = Transcriber()
        check = verify.check_latency(source=mic, speaker=Speaker(), transcriber=stt, clock=clock)
        self.assertEqual(check.status, verify.PASS, check.detail)
        self.assertIn("endpoint", check.detail)
        self.assertIn("100% words", check.detail)
        self.assertTrue(stt.pcm)

    def test_silence_means_the_mic_never_heard_it(self) -> None:
        class Speaker:
            def speak(self, text):
                pass

        class Transcriber:
            def transcribe(self, pcm, rate):
                raise AssertionError("must not transcribe nothing")

        check = verify.check_latency(source=ScriptedMic([]), speaker=Speaker(), transcriber=Transcriber(),
                                     clock=FakeClock(), timeout=2)
        self.assertEqual(check.status, verify.FAIL)
        self.assertIn("never heard", check.detail)


if __name__ == "__main__":
    unittest.main()
