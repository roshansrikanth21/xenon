"""Speech-to-text benchmark that needs no microphone.

The installed SAPI voices read a set of real Xenon commands into 16 kHz WAV.
Each clip is also tested quiet (-24 dB) and noisy (fan-like noise at 10 dB SNR),
because that is where a laptop mic fails. Every model being compared gets the
same clips, and the report gives word error rate (WER) and seconds per clip.

`xenon verify --stt-bench` runs it. It's synthetic speech, so the absolute
numbers flatter every model, but the comparison between settings holds.
"""
from __future__ import annotations

import os
import re
import tempfile
import time
import wave
from dataclasses import dataclass
from typing import Callable, Iterable

PHRASES = (
    "Xenon, open Spotify",
    "play Blinding Lights by The Weeknd",
    "set the brightness to forty percent",
    "email Priya saying I will be ten minutes late",
    "what is the weather in Bengaluru tomorrow",
    "ask Claude to fix the failing tests",
    "turn the volume down a little",
    "set a timer for fifteen minutes",
    "what time is it in Tokyo right now",
    "check my email",
    "open WhatsApp and message Mom",
    "pause the music",
)


def words(text: str) -> list[str]:
    text = text.lower().replace("'", "").replace("%", " percent")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    numbers = {"40": "forty", "10": "ten", "15": "fifteen"}
    out: list[str] = []
    for word in text.split():
        out.extend(numbers.get(word, word).split())
    return out


def wer(reference: str, hypothesis: str) -> float:
    ref, hyp = words(reference), words(hypothesis)
    if not ref:
        return 0.0 if not hyp else 1.0
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h))
        prev = cur
    return prev[-1] / len(ref)


def synthesize(text: str, voice: str = "", rate: int = 0) -> bytes:
    """16 kHz mono PCM16 of a SAPI voice reading ``text``."""
    import win32com.client

    path = os.path.join(tempfile.gettempdir(), f"xenon-bench-{os.getpid()}.wav")
    stream = win32com.client.Dispatch("SAPI.SpFileStream")
    fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
    fmt.Type = 18  # SAFT16kHz16BitMono
    stream.Format = fmt
    stream.Open(path, 3)  # SSFMCreateForWrite
    engine = win32com.client.Dispatch("SAPI.SpVoice")
    if voice:
        for token in engine.GetVoices():
            if voice.lower() in str(token.GetAttribute("Name")).lower():
                engine.Voice = token
    engine.Rate = rate
    engine.AudioOutputStream = stream
    engine.Speak(text, 0)
    stream.Close()
    try:
        with wave.open(path, "rb") as handle:
            return handle.readframes(handle.getnframes())
    finally:
        os.remove(path)


def variants(pcm: bytes, seed: int = 7) -> dict[str, bytes]:
    import numpy as np

    clean = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    rng = np.random.default_rng(seed)
    # Fan-like noise: white noise, low-passed with a moving average.
    noise = np.convolve(rng.standard_normal(clean.size), np.ones(8) / 8, mode="same")
    signal_power = float(np.mean(clean ** 2)) or 1.0
    noise *= np.sqrt(signal_power / (10 ** (10 / 10)) / (float(np.mean(noise ** 2)) or 1.0))

    def pack(x):
        return np.clip(x, -32768, 32767).astype(np.int16).tobytes()

    return {"clean": pcm, "quiet": pack(clean * 10 ** (-24 / 20)), "noisy": pack(clean + noise)}


@dataclass
class Score:
    name: str
    wer: dict[str, float]
    seconds: float
    misses: list[tuple[str, str]]


def run(transcribers: dict[str, object], phrases: Iterable[str] = PHRASES,
        voices: Iterable[str] = ("David", "Zira"),
        synth: Callable[[str, str], bytes] | None = None) -> list[Score]:
    clips = []
    for phrase in phrases:
        for voice in voices:
            pcm = (synth or synthesize)(phrase, voice)
            for kind, audio in variants(pcm).items():
                clips.append((phrase, kind, audio))
    scores = []
    for name, transcriber in transcribers.items():
        if hasattr(transcriber, "warmup"):
            transcriber.warmup()
        errors: dict[str, list[float]] = {}
        misses: list[tuple[str, str]] = []
        started = time.perf_counter()
        for phrase, kind, audio in clips:
            heard = transcriber.transcribe(audio, 16000)
            err = wer(phrase, heard)
            errors.setdefault(kind, []).append(err)
            if err > 0 and len(misses) < 8:
                misses.append((f"{kind}: {phrase}", heard))
        elapsed = (time.perf_counter() - started) / max(1, len(clips))
        scores.append(Score(name, {k: sum(v) / len(v) for k, v in errors.items()}, elapsed, misses))
    return scores


def format_scores(scores: list[Score]) -> str:
    lines = [f"{'setting':34} {'clean':>6} {'quiet':>6} {'noisy':>6} {'s/clip':>7}"]
    for s in scores:
        lines.append(f"{s.name:34} {s.wer.get('clean', 0):6.1%} {s.wer.get('quiet', 0):6.1%} "
                     f"{s.wer.get('noisy', 0):6.1%} {s.seconds:7.2f}")
    return "\n".join(lines)
