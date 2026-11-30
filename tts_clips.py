"""Render narration text into WAV clips with the voice line's own TTS.

Run with the backtalk virtualenv's python (present.py does this for you):
    python tts_clips.py jobs.json
jobs.json is a list of {"text": "...", "out": "C:/path/clip.wav"}.
"""
import json
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backtalk"))
import numpy as np  # noqa: E402
from backtalk import mouth  # noqa: E402


def render(text, out):
    rate, parts = None, []
    for sentence in mouth.split_sentences(text):
        for r, pcm in mouth.synth_stream(sentence):
            rate = rate or r
            parts.append(np.asarray(pcm, dtype=np.int16))
    if not parts:
        raise SystemExit(f"no audio rendered for: {text[:40]}")
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.concatenate(parts).tobytes())


if __name__ == "__main__":
    for job in json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")):
        render(job["text"], job["out"])
        print("ok", job["out"], flush=True)
