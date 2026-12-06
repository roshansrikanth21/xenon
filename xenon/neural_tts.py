"""Kokoro: a local neural voice in place of SAPI's David and Zira.

Kokoro-82M (Apache-2.0) runs on the CPU through onnxruntime. On this laptop a
warm model makes a short sentence in 0.4-1.0 s and speaks about 2.4x faster
than real time. Replies are spoken a sentence at a time, so the first words
play while the rest is still being made.

``KokoroSpeaker`` has the same surface as ``audio.SapiSpeaker``:
* ``speak`` / ``speak_async`` / ``stop`` / ``is_speaking``;
* ``set_volume``, applied live in the audio callback, so barge-in ducking works
  mid-word;
* ``volume`` and ``output``.

``make_speaker()`` picks the engine: ``XENON_TTS_ENGINE`` is auto (Kokoro when
its files are present), kokoro or sapi.

Model files live in ``%APPDATA%\\xenon\\tts``: ``kokoro-v1.0.int8.onnx`` and
``voices-v1.0.bin`` from the kokoro-onnx releases. Nothing leaves the PC.
"""
from __future__ import annotations

import os
import re
import threading
from collections import deque
from pathlib import Path
from typing import Callable

SAMPLE_RATE = 24000
DEFAULT_VOICE = "af_heart"
MODEL_FILE = "kokoro-v1.0.int8.onnx"
VOICES_FILE = "voices-v1.0.bin"


def model_dir() -> Path:
    custom = os.environ.get("XENON_TTS_MODEL_DIR", "").strip()
    if custom:
        return Path(custom).expanduser()
    return Path(os.environ.get("APPDATA") or Path.home()) / "xenon" / "tts"


def available(directory: Path | None = None) -> bool:
    directory = directory or model_dir()
    if not ((directory / MODEL_FILE).is_file() and (directory / VOICES_FILE).is_file()):
        return False
    try:
        import kokoro_onnx  # noqa: F401
        import sounddevice  # noqa: F401
    except ImportError:
        return False
    return True


_SPLIT = re.compile(r"(?<=[.!?;:])\s+")


def chunks(text: str, first_max: int = 60, max_len: int = 220) -> list[str]:
    """Sentences, with a long first sentence cut at a comma so the first audio
    starts sooner, and very long ones cut so each synthesis stays short."""
    out: list[str] = []
    for sentence in _SPLIT.split(text.strip()):
        sentence = sentence.strip()
        if not sentence:
            continue
        limit = first_max if not out else max_len
        while len(sentence) > limit:
            cut = max(sentence.rfind(", ", 0, limit), sentence.rfind(" ", 0, limit) if len(sentence) > max_len else -1)
            if cut < 15:
                break
            out.append(sentence[:cut + 1].strip())
            sentence = sentence[cut + 1:].strip()
            limit = max_len
        out.append(sentence)
    return out


def _resolve_output(selector: str) -> int | None:
    """sounddevice index for the speaker Xenon's audio settings name (MME,
    which resamples 24 kHz for any device; names are cut at 31 characters)."""
    if not selector:
        return None
    try:
        import sounddevice as sd

        apis = sd.query_hostapis()
        wanted = selector.lower()
        best = None
        for index, device in enumerate(sd.query_devices()):
            if device["max_output_channels"] <= 0:
                continue
            name = device["name"].lower()
            if name and (wanted.startswith(name) or name in wanted or wanted in name):
                if apis[device["hostapi"]]["name"] == "MME":
                    return index
                best = best if best is not None else index
        return best
    except Exception:
        return None


class KokoroSpeaker:
    def __init__(self, voice: str | None = None, speed: float | None = None, volume: int | None = None,
                 output: str | None = None, engine=None, stream_factory: Callable | None = None) -> None:
        self._voice = voice or os.environ.get("XENON_KOKORO_VOICE", "").strip() or DEFAULT_VOICE
        try:
            self._speed = float(os.environ.get("XENON_KOKORO_SPEED", "1.05")) if speed is None else float(speed)
        except ValueError:
            self._speed = 1.05
        self._speed = min(1.6, max(0.6, self._speed))
        try:
            vol = int(os.environ.get("XENON_TTS_VOLUME", "100")) if volume is None else int(volume)
        except ValueError:
            vol = 100
        self._volume = max(0, min(100, vol))
        self._engine = engine
        self._engine_lock = threading.Lock()
        self._stream_factory = stream_factory
        if output is None:
            try:
                from xenon.audio_settings import current_output

                output = current_output()
            except Exception:
                output = os.environ.get("XENON_TTS_OUTPUT", "")
        self._output_name = output or ""
        self._device = _resolve_output(self._output_name) if stream_factory is None else None
        self._queue: deque = deque()
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None
        self._stream = None
        self._producing = False
        self._playing = False

    # -- model -------------------------------------------------------------

    def _kokoro(self):
        with self._engine_lock:
            if self._engine is None:
                import onnxruntime as ort
                from kokoro_onnx import Kokoro

                folder = model_dir()
                options = ort.SessionOptions()
                # 8 threads measured fastest on this 16-thread laptop (1.44 s vs
                # 1.66 s default for two short sentences).
                options.intra_op_num_threads = min(8, os.cpu_count() or 4)
                session = ort.InferenceSession(str(folder / MODEL_FILE), options,
                                               providers=["CPUExecutionProvider"])
                self._engine = Kokoro.from_session(session, str(folder / VOICES_FILE))
                if self._voice not in set(self._engine.get_voices()):
                    self._voice = DEFAULT_VOICE
            return self._engine

    def warmup(self) -> None:
        """Load and run the model once (~3 s cold), so the first reply is quick."""
        self._synth("Ready.")
        try:
            self._ensure_stream()
        except Exception:
            self._stream = None

    def _synth(self, text: str):
        import numpy as np

        engine = self._kokoro()
        lang = "en-gb" if self._voice.startswith(("bf_", "bm_")) else "en-us"
        with self._engine_lock:
            samples, rate = engine.create(text, voice=self._voice, speed=self._speed, lang=lang)
        samples = np.asarray(samples, dtype=np.float32)
        if rate != SAMPLE_RATE:
            from xenon.audio import resample_pcm16

            pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes()
            samples = np.frombuffer(resample_pcm16(pcm, rate, SAMPLE_RATE), dtype=np.int16).astype(np.float32) / 32768
        return samples

    # -- playback ----------------------------------------------------------

    def _callback(self, outdata, frames, _time, _status) -> None:
        import numpy as np

        out = np.zeros(frames, dtype=np.float32)
        filled = 0
        gain = self._volume / 100.0
        with self._lock:
            while filled < frames and self._queue:
                head = self._queue[0]
                take = min(frames - filled, len(head))
                out[filled:filled + take] = head[:take] * gain
                filled += take
                if take == len(head):
                    self._queue.popleft()
                else:
                    self._queue[0] = head[take:]
            self._playing = bool(self._queue) or filled > 0
        outdata[:, 0] = out

    def _open_stream(self):
        if self._stream_factory is not None:
            return self._stream_factory(self._callback)
        import sounddevice as sd

        return sd.OutputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", device=self._device,
                               callback=self._callback, blocksize=1024, latency="low")

    def _ensure_stream(self):
        """One output stream, opened on the first reply and kept: opening the
        device costs ~0.6 s, too much to pay on every answer. Idle, it plays
        silence."""
        if self._stream is None:
            stream = self._open_stream()
            stream.start()
            self._stream = stream
        return self._stream

    def close(self) -> None:
        self.stop()
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def _run(self, parts: list[str]) -> None:
        import time

        try:
            try:
                self._ensure_stream()
            except Exception:
                self._stream = None  # device gone (unplugged headphones): open afresh
                self._ensure_stream()
            for part in parts:
                if self._cancel.is_set():
                    break
                samples = self._synth(part)
                if self._cancel.is_set():
                    break
                with self._lock:
                    self._queue.append(samples)
                    self._playing = True
            self._producing = False
            while not self._cancel.is_set():
                with self._lock:
                    if not self._queue:
                        break
                time.sleep(0.02)
            if not self._cancel.is_set():
                time.sleep(0.12)  # let the device drain its last buffer
        finally:
            self._producing = False
            with self._lock:
                self._queue.clear()
                self._playing = False

    # -- the SapiSpeaker surface --------------------------------------------

    def speak_async(self, text: str) -> None:
        parts = chunks(text or "")
        if not parts:
            return
        self.stop()
        self._cancel = threading.Event()
        self._producing = True
        self._worker = threading.Thread(target=self._run, args=(parts,), name="xenon-kokoro", daemon=True)
        self._worker.start()

    def speak(self, text: str) -> None:
        self.speak_async(text)
        worker = self._worker
        if worker is not None:
            worker.join()

    def stop(self) -> None:
        self._cancel.set()
        with self._lock:
            self._queue.clear()
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)
        self._worker = None

    def is_speaking(self) -> bool:
        worker = self._worker
        return worker is not None and worker.is_alive() and (self._producing or self._playing)

    def set_volume(self, volume: int) -> None:
        self._volume = int(max(0, min(100, volume)))

    @property
    def volume(self) -> int:
        return self._volume

    @property
    def output(self) -> str:
        return self._output_name

    @property
    def voice(self) -> str:
        return self._voice


def make_speaker(output: str | None = None):
    """The speaker the voice loop uses: Kokoro when it's installed, else SAPI."""
    from xenon.audio import SapiSpeaker

    engine = os.environ.get("XENON_TTS_ENGINE", "auto").strip().lower()
    if engine in {"kokoro", "neural", "auto"} and available():
        try:
            return KokoroSpeaker(output=output)
        except Exception:
            if engine != "auto":
                raise
    return SapiSpeaker() if output is None else SapiSpeaker(output=output)
