"""Do the Music tab's names help Qwen3-ASR spell them (design doc v2/07 §3.8)? Each clip is transcribed twice, without and with the names, and the
table shows what came out, whether each name was written as spelled, and the time each took.

    .venv-speech/bin/speech-names-check clips/                     # <clip>.wav (16 kHz mono) beside <clip>.txt, which holds what was said
    .venv-speech/bin/speech-names-check clips/ --make-synthetic    # first fill the folder with clips spoken by macOS's `say`
    .venv-speech/bin/speech-names-check clips/ --names "eill, YOASOBI"

A synthetic clip is the name spelt the way it sounds ("ale" for eill), spoken by a computer voice. It shows whether the list can work at all;
recordings of the household saying the names are the real test.
"""

import argparse
import subprocess
import time
import wave
from pathlib import Path
from typing import NamedTuple

import numpy as np

from music.settings import load_music_settings
from music.store import live_names
from speech_server.audio import RECOGNIZER_SAMPLE_RATE
from speech_server.models import QwenRecognizer
from speech_server.settings import load_speech_settings

SAY_VOICE = "Samantha"
PCM_16_BIT_SCALE = 32768.0
# What `say` is given, spelt the way the name sounds, and what the recognizer should write.
SYNTHETIC_CLIPS = {
    "eill_song": ("play Pre-Romance by ale", "play Pre-Romance by eill"),
    "eill_shortcut": ("play my ale song", "play my eill song"),
    "yoasobi": ("play yo ah so bee", "play YOASOBI"),
    "fujii_kaze": ("play Shinunoga E-Wa by foo jee ee kah zeh", "play Shinunoga E-Wa by Fujii Kaze"),
    "aimyon": ("play Marigold by eye me yon", "play Marigold by Aimyon"),
    "kenshi_yonezu": ("play Lemon by ken she yo neh zoo", "play Lemon by Kenshi Yonezu"),
    "control_weather": ("what's the weather tomorrow", "what's the weather tomorrow"),
    "control_podcast": ("play the latest episode of Hard Fork", "play the latest episode of Hard Fork"),
}
SYNTHETIC_NAMES = ["eill", "YOASOBI", "Fujii Kaze", "Aimyon", "Kenshi Yonezu"]


class Clip(NamedTuple):
    name: str
    said: str
    audio: np.ndarray


class Heard(NamedTuple):
    text: str
    seconds: float


def main() -> None:
    arguments = parse_args()
    if arguments.make_synthetic:
        make_synthetic_clips(arguments.clips)
    names = [name.strip() for name in arguments.names.split(",") if name.strip()] if arguments.names else default_names(arguments.make_synthetic)
    settings = load_speech_settings()
    recognizer = QwenRecognizer(settings, live_names(0))
    recognizer.warm_up()
    with_names = settings.asr.context_with(names)
    rows = [(clip, heard(recognizer, clip, settings.asr.context), heard(recognizer, clip, with_names)) for clip in read_clips(arguments.clips)]
    print(report(rows, names))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="speech-names-check", description="Transcribe clips without and with the names to listen for.")
    parser.add_argument("clips", type=Path, help="a folder of <clip>.wav files, each with a <clip>.txt holding what was said")
    parser.add_argument("--make-synthetic", action="store_true", help="first write the built-in clips into the folder with macOS's say")
    parser.add_argument("--names", help="comma-separated names (default: the built-in clips' names with --make-synthetic, else the live list)")
    return parser.parse_args()


def default_names(synthetic: bool) -> list[str]:
    if synthetic:
        return SYNTHETIC_NAMES
    names = live_names(load_music_settings().tab.names_limit)
    names.refresh()
    return names.built


def make_synthetic_clips(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for clip_name, (spoken, written) in SYNTHETIC_CLIPS.items():
        subprocess.run(["say", "-v", SAY_VOICE, "-o", str(folder / f"{clip_name}.wav"), "--file-format=WAVE", f"--data-format=LEI16@{RECOGNIZER_SAMPLE_RATE}", spoken], check=True)
        (folder / f"{clip_name}.txt").write_text(written + "\n")


def read_clips(folder: Path) -> list[Clip]:
    return [Clip(path.stem, path.with_suffix(".txt").read_text().strip(), wav_samples(path)) for path in sorted(folder.glob("*.wav")) if path.with_suffix(".txt").exists()]


def wav_samples(path: Path) -> np.ndarray:
    with wave.open(str(path)) as recording:
        if (recording.getframerate(), recording.getnchannels(), recording.getsampwidth()) != (RECOGNIZER_SAMPLE_RATE, 1, 2):
            raise ValueError(f"{path}: needs 16 kHz mono 16-bit; convert it with: afconvert -f WAVE -d LEI16@16000 -c 1 in.m4a {path.name}")
        frames = recording.readframes(recording.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / PCM_16_BIT_SCALE


def heard(recognizer: QwenRecognizer, clip: Clip, context: str) -> Heard:
    started = time.perf_counter()
    text = recognizer.transcribe_with_context(clip.audio, context)
    return Heard(text, time.perf_counter() - started)


def report(rows: list[tuple[Clip, Heard, Heard]], names: list[str]) -> str:
    lines = [f"names: {', '.join(names) or '(none)'}", "", "| Clip | Said | Without the names | With the names |", "|---|---|---|---|"]
    lines += [f"| {clip.name} | {clip.said} | {cell(without, clip, names)} | {cell(with_names, clip, names)} |" for clip, without, with_names in rows]
    without_right, with_right = (sum(names_spelt_right(row[column], row[0], names) for row in rows) for column in (1, 2))
    named = sum(bool(names_in(row[0].said, names)) for row in rows)
    without_seconds, with_seconds = (sum(row[column].seconds for row in rows) / max(len(rows), 1) for column in (1, 2))
    lines += ["", f"Names spelt right: {without_right} of {named} clips without the list, {with_right} of {named} with it."]
    lines += [f"Mean time per clip: {without_seconds:.3f} s without, {with_seconds:.3f} s with."]
    return "\n".join(lines)


def cell(heard_text: Heard, clip: Clip, names: list[str]) -> str:
    mark = "✓ " if names_in(clip.said, names) and names_spelt_right(heard_text, clip, names) else ""
    return f"{mark}{heard_text.text} ({heard_text.seconds:.2f} s)"


def names_in(said: str, names: list[str]) -> list[str]:
    return [name for name in names if name.lower() in said.lower()]


def names_spelt_right(heard_text: Heard, clip: Clip, names: list[str]) -> bool:
    expected = names_in(clip.said, names)
    return bool(expected) and all(name.lower() in heard_text.text.lower() for name in expected)


if __name__ == "__main__":
    main()
