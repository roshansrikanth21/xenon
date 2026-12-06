"""Test-wide setup.

Xenon learns the user's habits into %APPDATA%\\xenon\\patterns.sqlite3.
Tests drive the real voice and typed paths, which record each exchange,
so without this they wrote fake requests ("do open notepad") into the
user's real habit store. Tests that exercise the store build their own
``PatternStore`` on a temp path, which this switch does not affect.
"""
import os

os.environ["XENON_PATTERNS"] = "off"

# The voice paths build their speaker through neural_tts.make_speaker(). On a
# PC with the Kokoro model installed it would load the real model and open the
# real speakers, past the fakes the tests patch into xenon.audio.SapiSpeaker.
os.environ["XENON_TTS_ENGINE"] = "sapi"
