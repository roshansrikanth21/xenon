"""Real-hardware checks, so "it works" is not just a unit test's opinion.

The unit suite uses fakes on purpose: no test should open your microphone,
change your speaker volume, or wait on a real speech model. This module is the
other half. It touches the actual machine and prints what really happened:

    python -m xenon verify            # read-only checks
    python -m xenon verify --mic      # open the microphone for one second
    python -m xenon verify --speak    # say one sentence through SAPI
    python -m xenon verify --duck     # duck other apps for 1.5 s, then restore
    python -m xenon verify --all      # all of the above
    python -m xenon verify --noise    # 15 s of room noise: does the endpointer false-trigger?
    python -m xenon verify --latency  # Xenon speaks, the mic hears it: endpoint + STT time

Exit code is 0 unless a check that should work actually failed.
"""
from __future__ import annotations

import math
import os
import sys
import time
from dataclasses import dataclass

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str

    def line(self) -> str:
        return f"{self.status:<4} {self.name:<14} {self.detail}"


def _result(name: str, status: str, detail: str) -> Check:
    return Check(name, status, detail)


def check_platform() -> Check:
    if sys.platform != "win32":
        return _result("platform", FAIL, f"{sys.platform} (Xenon targets Windows 11)")
    return _result("platform", PASS, f"Windows, Python {sys.version.split()[0]}")


def check_voice_deps() -> Check:
    missing = []
    for module in ("sounddevice", "faster_whisper"):
        try:
            __import__(module)
        except Exception:
            missing.append(module)
    if missing:
        return _result("voice deps", FAIL, "missing " + ", ".join(missing) + ' (pip install -e ".[voice]")')
    return _result("voice deps", PASS, "sounddevice + faster-whisper import")


def check_sapi(speak: bool = False) -> Check:
    from xenon.audio import SapiSpeaker, list_voices

    try:
        voices = list_voices()
    except Exception as error:
        return _result("sapi", FAIL, f"voices unavailable: {error}")
    if not voices:
        return _result("sapi", FAIL, "no SAPI voices installed")
    speaker = SapiSpeaker()
    detail = f"{len(voices)} voice(s): {voices[0]}"
    if speaker.output:
        detail += f"; output: {speaker.output}"
    if speak:
        try:
            speaker.speak("Xenon audio check. If you can hear this, speech output works.")
        except Exception as error:
            return _result("sapi", FAIL, f"speak failed: {error}")
        detail += " - spoke one sentence"
    return _result("sapi", PASS, detail)


def check_microphone(record: bool = False, seconds: float = 1.0) -> Check:
    try:
        import sounddevice as sd
    except Exception as error:
        return _result("microphone", FAIL, f"sounddevice unavailable: {error}")
    try:
        inputs = [
            (index, device)
            for index, device in enumerate(sd.query_devices())
            if int(device.get("max_input_channels", 0)) > 0
        ]
    except Exception as error:
        return _result("microphone", FAIL, f"device query failed: {error}")
    if not inputs:
        return _result("microphone", FAIL, "no input device")
    from xenon import audio_settings

    selected = audio_settings.current_input()
    name = audio_settings.describe_input(selected)
    detail = f"{len(inputs)} input device(s)"
    if name:
        detail += f"; selected: {name} (#{selected})"
    else:
        default_index, default_name = audio_settings.default_input()
        detail += f"; system default: {default_name or inputs[0][1].get('name')} (#{default_index})"
    if not record:
        return _result("microphone", PASS, detail + " - not opened (use --mic)")
    from xenon.audio import MicrophoneSource

    source = MicrophoneSource(device=selected)
    try:
        samples = []
        deadline = time.monotonic() + max(0.2, seconds)
        while time.monotonic() < deadline:
            samples.extend(source.read_frame())
    except Exception as error:
        return _result("microphone", FAIL, f"capture failed: {error}")
    finally:
        source.close()
    peak = max((abs(value) for value in samples), default=0.0)
    return _result("microphone", PASS, detail + f" - {len(samples)} samples, peak {peak:.3f}")


def check_ducker(duck: bool = False, seconds: float = 1.5) -> Check:
    from xenon.duck import NullDucker, make_ducker

    ducker = make_ducker()
    if isinstance(ducker, NullDucker):
        return _result("ducker", SKIP, "pycaw unavailable or XENON_DUCK=off")
    if not duck:
        return _result("ducker", PASS, "pycaw ready - not exercised (use --duck)")
    try:
        count = ducker.duck()
        time.sleep(max(0.2, seconds))
    finally:
        ducker.restore()
    if count == 0:
        return _result("ducker", PASS, "no other app is playing audio right now")
    return _result("ducker", PASS, f"ducked and restored {count} app session(s) for {seconds:.1f}s")


def _open_mic():
    from xenon import audio_settings
    from xenon.audio import MicrophoneSource

    return MicrophoneSource(device=audio_settings.current_input())


def check_noise(seconds: float = 15.0, source=None, detector=None, clock=time.monotonic) -> Check:
    """Listen to the room (stay quiet) with the voice loop's own endpointer.

    Every utterance it closes in silence is a false trigger: in voice mode that
    is a needless Whisper run, and in always-listening mode a possible command.
    This is how the energy endpointer is judged in a noisy room (fan, TV,
    keyboard, music) before deciding whether to replace it with WebRTC VAD.
    """
    from xenon.audio import voice_detector

    try:
        source = source or _open_mic()
    except Exception as error:
        return _result("noise", FAIL, f"microphone unavailable: {error}")
    detector = detector or voice_detector()
    triggers, onsets, levels, was = 0, 0, [], False
    try:
        deadline = clock() + max(1.0, seconds)
        while clock() < deadline:
            frame = source.read_frame()
            if frame:
                levels.append(math.sqrt(sum(v * v for v in frame) / len(frame)))
            if detector.feed(frame) is not None:
                triggers += 1
            if detector.speaking and not was:
                onsets += 1
            was = detector.speaking
    except Exception as error:
        return _result("noise", FAIL, f"capture failed: {error}")
    finally:
        try:
            source.close()
        except Exception:
            pass
    levels.sort()
    median = levels[len(levels) // 2] if levels else 0.0
    detail = (f"{seconds:.0f}s: median level {median:.4f}, floor {getattr(detector, 'noise_floor', 0.0):.4f}, "
              f"{onsets} onset(s), {triggers} false utterance(s)")
    if not levels or levels[-1] == 0.0:
        # every sample exactly zero: no real room is that quiet, the input is muted or blocked
        return _result("noise", FAIL, detail + " - the microphone delivered pure silence (muted, privacy switch, "
                       "or Windows mic access off for desktop apps); nothing was measured")
    if triggers:
        return _result("noise", FAIL, detail + " - raise XENON_VAD_THRESHOLD, or this room needs a real VAD")
    return _result("noise", PASS, detail)


LATENCY_PHRASE = "Xenon, what time is it in Tokyo right now?"


def check_latency(source=None, speaker=None, transcriber=None, detector=None,
                  clock=time.monotonic, timeout: float = 12.0) -> Check:
    """Mic in the loop, end to end: Xenon says a sentence through the speakers
    while the microphone listens through the real endpointer and Whisper.

    Reports the time from the end of the spoken sentence to (a) the endpointer
    closing the utterance and (b) the transcript being ready, which is what a
    user feels as "I stopped talking, it understood". Needs speakers the mic can
    hear (not headphones).
    """
    import threading

    from xenon.audio import SapiSpeaker, voice_detector

    try:
        source = source or _open_mic()
        speaker = speaker or SapiSpeaker()
        if transcriber is None:
            from xenon.audio import WhisperTranscriber

            transcriber = WhisperTranscriber(os.environ.get("XENON_WHISPER_MODEL", "base.en"),
                                             os.environ.get("XENON_WHISPER_DEVICE", "cpu"),
                                             os.environ.get("XENON_WHISPER_COMPUTE", "int8"))
        t0 = clock()
        if hasattr(transcriber, "warmup"):
            transcriber.warmup()
        load_ms = (clock() - t0) * 1000
    except Exception as error:
        return _result("latency", FAIL, f"setup failed: {error}")
    detector = detector or voice_detector()
    spoken: dict = {}

    def talk() -> None:
        try:
            speaker.speak(LATENCY_PHRASE)
        except Exception as error:
            spoken["error"] = error
        spoken["end"] = clock()

    pcm = None
    try:
        for _ in range(10):                 # settle the adaptive floor on the room first
            detector.feed(source.read_frame())
        threading.Thread(target=talk, daemon=True, name="xenon-verify-talk").start()
        deadline = clock() + timeout
        while clock() < deadline and pcm is None:
            pcm = detector.feed(source.read_frame())
        endpoint = clock()
    except Exception as error:
        return _result("latency", FAIL, f"capture failed: {error}")
    finally:
        try:
            source.close()
        except Exception:
            pass
    if "error" in spoken:
        return _result("latency", FAIL, f"speak failed: {spoken['error']}")
    if pcm is None:
        return _result("latency", FAIL, "the microphone never heard the sentence (headphones? mic muted?)")
    try:
        text = transcriber.transcribe(pcm, getattr(source, "sample_rate", 16000))
    except Exception as error:
        return _result("latency", FAIL, f"transcription failed: {error}")
    done = clock()
    end = spoken.get("end", endpoint)
    words = {w.strip(",.?!").lower() for w in LATENCY_PHRASE.split()}
    heard = {w.strip(",.?!").lower() for w in text.split()}
    match = len(words & heard) / len(words)
    detail = (f"endpoint {max(0.0, endpoint - end) * 1000:.0f} ms after speech, "
              f"STT {(done - endpoint) * 1000:.0f} ms, total {max(0.0, done - end) * 1000:.0f} ms "
              f"(model load {load_ms:.0f} ms); heard {text!r} ({match:.0%} words)")
    return _result("latency", PASS if match >= 0.5 else FAIL, detail)


def check_uia() -> Check:
    try:
        from pywinauto.uia_defines import IUIA

        client = IUIA().ui_automation_client
        if client is None:
            return _result("uia", FAIL, "UI Automation client did not start")
    except Exception as error:
        return _result("uia", FAIL, f"UI Automation unavailable: {error}")
    return _result("uia", PASS, "UI Automation client ready")


def check_profile() -> Check:
    from xenon.field_assistant import profile_path

    path = profile_path()
    if not os.path.exists(path):
        return _result("profile", SKIP, f"no {path} yet - form suggestions stay empty until you add it")
    return _result("profile", PASS, path)


def run(speak: bool = False, record: bool = False, duck: bool = False,
        noise: bool = False, latency: bool = False) -> list[Check]:
    extra = ([check_noise()] if noise else []) + ([check_latency()] if latency else [])
    return extra + [
        check_platform(),
        check_voice_deps(),
        check_sapi(speak=speak),
        check_microphone(record=record),
        check_ducker(duck=duck),
        check_uia(),
        check_profile(),
    ]


def report(checks: list[Check]) -> int:
    for check in checks:
        print(check.line())
    failed = [check for check in checks if check.status == FAIL]
    print()
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed or skipped; {len(failed)} failed.")
    return 1 if failed else 0
