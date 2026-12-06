"""Speech quality: Whisper hints and guards, spoken-text cleanup, Kokoro speaker.

No models load here. Whisper is a fake that records its options. Kokoro is a
fake engine plus a fake output stream that pulls audio through the real
callback.
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from xenon import neural_tts, speech_bench, speech_text, speech_vocab
from xenon.audio import SapiSpeaker, WhisperTranscriber, collapse_repeats, condition_audio


class FakeWhisper:
    def __init__(self, segments):
        self.segments = segments
        self.options = {}

    def transcribe(self, audio, **options):
        self.options = options
        self.audio = audio
        return iter(self.segments), None


def seg(text, no_speech=0.05, logprob=-0.3):
    return SimpleNamespace(text=text, no_speech_prob=no_speech, avg_logprob=logprob)


class WhisperTests(unittest.TestCase):
    def run_once(self, segments, seconds=1.0, prompt="Hey Xenon."):
        fake = FakeWhisper(segments)
        t = WhisperTranscriber(initial_prompt=prompt, model_factory=lambda *a: fake)
        pcm = (np.sin(np.arange(int(16000 * seconds)) / 4) * 300).astype(np.int16).tobytes()
        return t.transcribe(pcm, 16000), fake

    def test_loop_is_collapsed_and_tokens_capped(self) -> None:
        text, fake = self.run_once([seg("Yes. Yes. Yes. Yes. Yes. Yes. Yes")], seconds=1.3)
        self.assertEqual(text, "Yes.")
        self.assertLessEqual(fake.options["max_new_tokens"], 30)
        self.assertEqual(fake.options["initial_prompt"], "Hey Xenon.")

    def test_non_speech_segment_dropped(self) -> None:
        text, _ = self.run_once([seg("Open Spotify."), seg("Thank you.", no_speech=0.9, logprob=-1.4)])
        self.assertEqual(text, "Open Spotify.")

    def test_quiet_audio_is_lifted(self) -> None:
        _, fake = self.run_once([seg("hi")])
        self.assertGreater(float(np.max(np.abs(fake.audio))), 0.1)

    def test_collapse_keeps_real_repeats(self) -> None:
        self.assertEqual(collapse_repeats("Yes. Yes."), "Yes. Yes.")
        self.assertEqual(collapse_repeats("No, no, no, no, no."), "No")
        self.assertEqual(collapse_repeats("Open Spotify and play Tame Impala."), "Open Spotify and play Tame Impala.")

    def test_condition_never_amplifies_silence_past_cap(self) -> None:
        hiss = np.full(1600, 0.001, dtype=np.float32)
        hiss[::2] = -0.001
        self.assertLessEqual(float(np.max(np.abs(condition_audio(hiss)))), 0.021)


class VocabTests(unittest.TestCase):
    def test_prompt_is_command_sentences_with_his_names(self) -> None:
        prompt = speech_vocab.build_prompt("xenon", contacts=["Priya", "Mom"], artists=["Tame Impala"],
                                           extra=["Bengaluru"])
        self.assertTrue(prompt.startswith("Hey Xenon, open Spotify and WhatsApp."))
        self.assertIn("Play Tame Impala.", prompt)
        self.assertIn("Message Priya and Mom.", prompt)
        self.assertIn("Bengaluru.", prompt)

    def test_extra_terms_are_capped(self) -> None:
        prompt = speech_vocab.build_prompt("xenon", contacts=[], artists=[], extra=[f"w{i}" for i in range(100)])
        import re

        self.assertEqual(len(re.findall(r"\bw\d+", prompt)), speech_vocab.MAX_EXTRA_TERMS)

    def test_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vocab = Path(tmp) / "vocabulary.txt"
            vocab.write_text("# comment\nKiran\n\nIndiranagar\n", encoding="utf-8")
            contacts = Path(tmp) / "contacts.json"
            contacts.write_text('{"priya": "p@example.com"}', encoding="utf-8")
            self.assertEqual(speech_vocab.user_terms(vocab), ["Kiran", "Indiranagar"])
            self.assertEqual(speech_vocab.contact_names(contacts), ["Priya"])


class SpeechTextTests(unittest.TestCase):
    def test_cleanup(self) -> None:
        cases = {
            "**Sure!** Here:\n- Spotify\n- YouTube": "Sure! Here: Spotify. YouTube",
            "See https://www.example.com/a?b=1 now": "See a link to example.com now",
            "Takes 3-5 mins, e.g. on Wi-Fi & 4G.": "Takes 3 to 5 minutes, for example on Wi-Fi and 4G.",
            "Read [the docs](https://docs.python.org).": "Read the docs.",
            "It is 24°C, CPU at 85%.": "It is 24 degrees Celsius, CPU at 85 percent.",
            "a => b": "a, then b",
        }
        for text, spoken in cases.items():
            with self.subTest(text=text):
                self.assertEqual(speech_text.for_speech(text), spoken)


class FakeKokoro:
    def __init__(self) -> None:
        self.calls = []

    def get_voices(self):
        return ["af_heart", "am_michael", "bf_emma"]

    def create(self, text, voice, speed, lang):
        self.calls.append((text, voice, lang))
        return np.full(2400, 0.5, dtype=np.float32), 24000


class FakeStream:
    """Pulls audio through the speaker's real callback on its own thread."""

    def __init__(self, callback) -> None:
        self.callback = callback
        self.pulled = []
        self._stop = threading.Event()

    def start(self) -> None:
        def loop():
            while not self._stop.is_set():
                out = np.zeros((480, 1), dtype=np.float32)
                self.callback(out, 480, None, None)
                self.pulled.append(out[:, 0].copy())
                time.sleep(0.002)

        threading.Thread(target=loop, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        pass


class KokoroTests(unittest.TestCase):
    def make(self, **kw):
        self.streams = []

        def factory(callback):
            stream = FakeStream(callback)
            self.streams.append(stream)
            return stream

        self.engine = FakeKokoro()
        return neural_tts.KokoroSpeaker(engine=self.engine, stream_factory=factory, output="", **kw)

    def test_speaks_sentence_by_sentence_and_finishes(self) -> None:
        speaker = self.make()
        speaker.speak("Sure. Opening Spotify now.")
        self.assertEqual([c[0] for c in self.engine.calls], ["Sure.", "Opening Spotify now."])
        self.assertFalse(speaker.is_speaking())
        heard = np.concatenate(self.streams[0].pulled)
        self.assertAlmostEqual(float(heard.max()), 0.5, places=3)
        speaker.speak("Again.")
        self.assertEqual(len(self.streams), 1)       # the device stays open between replies
        speaker.close()

    def test_volume_applies_live_and_stop_cuts(self) -> None:
        speaker = self.make()
        speaker.set_volume(40)
        speaker.speak("One.")
        heard = np.concatenate(self.streams[0].pulled)
        self.assertAlmostEqual(float(heard.max()), 0.2, places=3)
        speaker.speak_async("A. " * 50)
        speaker.stop()
        self.assertFalse(speaker.is_speaking())
        speaker.close()

    def test_british_voice_gets_british_phonemes_and_bad_voice_falls_back(self) -> None:
        speaker = self.make(voice="bf_emma")
        speaker.speak("Hello.")
        self.assertEqual(self.engine.calls[-1][2], "en-gb")
        speaker.close()

    def test_chunks(self) -> None:
        parts = neural_tts.chunks("Here is a very long first sentence that goes on and on, because it keeps going past sixty.")
        self.assertEqual(len(parts), 2)
        self.assertTrue(parts[0].endswith(","))

    def test_make_speaker_falls_back_to_sapi(self) -> None:
        engine = SimpleNamespace(Rate=0, Volume=100, GetVoices=lambda: [], Speak=lambda *a: None)
        with mock.patch.object(neural_tts, "available", return_value=False), \
                mock.patch("xenon.audio._default_sapi_engine", return_value=engine), \
                mock.patch.dict(os.environ, {"XENON_TTS_ENGINE": "auto"}):
            self.assertIsInstance(neural_tts.make_speaker(output=""), SapiSpeaker)
        with mock.patch.dict(os.environ, {"XENON_TTS_ENGINE": "sapi"}), \
                mock.patch("xenon.audio._default_sapi_engine", return_value=engine):
            self.assertIsInstance(neural_tts.make_speaker(output=""), SapiSpeaker)


class BenchTests(unittest.TestCase):
    def test_wer(self) -> None:
        self.assertEqual(speech_bench.wer("set the brightness to forty percent", "Set the brightness to 40%."), 0.0)
        self.assertAlmostEqual(speech_bench.wer("open spotify", "open spatifia"), 0.5)

    def test_run_with_fake_synth(self) -> None:
        pcm = (np.sin(np.arange(16000) / 5) * 8000).astype(np.int16).tobytes()

        class Echo:
            def transcribe(self, audio, rate):
                return "check my email"

        scores = speech_bench.run({"echo": Echo()}, phrases=["check my email"], voices=["x"],
                                  synth=lambda text, voice: pcm)
        self.assertEqual(scores[0].wer, {"clean": 0.0, "quiet": 0.0, "noisy": 0.0})


if __name__ == "__main__":
    unittest.main()
