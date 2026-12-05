#!/usr/bin/env python3
"""Drive the presentation overlay that every face can show.

  python present.py show deck.json   publish a deck and open it on slide 1
  python present.py show deck.json --clips   same, plus a narration WAV per slide
                                     ("audio" field) for the phone page
  python present.py phone            prints "phone" if the phone page holds the voice, else "pc"
  python present.py goto N           jump to slide N (1-based)
  python present.py next | prev      step through the slides
  python present.py play [LEAD]      advance on a timer so the slides follow
                                     the narration ("say" words / 2.5 a
                                     second, or "secs"); LEAD seconds first.
                                     Closes the deck 10 s after the last one.
  python present.py close            hide the overlay

deck.json:
  {"title": "optional",
   "slides": [{"title": "...", "text": "...", "bullets": ["...", "..."],
               "source": "caption, e.g. the publication",
               "say": "what is spoken over this slide (sets its timing)",
               "image": "C:/pics/a.png  or  https://host/a.jpg",
               "video": "C:/clips/a.mp4  or  https://host/a.webm",
               "sound": false}]}

Images: png, jpg, gif, webp. Videos: mp4, webm (up to 200 MB); they loop,
muted unless "sound" is true (browsers may still refuse sound until the page
has been clicked once). All media is copied into .voice_present/media/ on
the bus, so the deck stays self-contained. Slides pile up like papers on a
table: the newest in the middle, earlier ones resting around the edges.
Standard library only.
"""
import json
import os
import re
import secrets
import shutil
import sys
import time
import urllib.request
from pathlib import Path

from server import PRESENT, PRESENT_AUDIO_TYPES, PRESENT_IMAGE_TYPES, PRESENT_VIDEO_TYPES

DECK = PRESENT / "deck.json"
MEDIA = PRESENT / "media"
HERE = Path(__file__).resolve().parent
TTS_PYTHON = HERE.parent / "backtalk" / ".venv" / "Scripts" / "python.exe"
REMOTE = PRESENT.parent / ".voice_remote"
IMAGE_MAX_BYTES = 10 * 1024 * 1024
VIDEO_MAX_BYTES = 200 * 1024 * 1024
END_HOLD_S = 10  # after the last narration, before the overlay fades out


def read_deck():
    try:
        return json.loads(DECK.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_deck(deck):
    PRESENT.mkdir(parents=True, exist_ok=True)
    tmp = DECK.with_suffix(".tmp")
    tmp.write_text(json.dumps(deck, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, DECK)  # the face never sees a half-written deck


def import_media(src, allowed, max_bytes):
    """Copy or download one image or video into the media folder; return its name."""
    ext = Path(src.split("?")[0]).suffix.lower()
    if ext not in allowed:
        raise SystemExit(f"file type not allowed ({ext or 'none'}): {src}")
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", Path(src.split("?")[0]).stem)[:40]
    name = f"{secrets.token_hex(4)}-{stem}{ext}"
    MEDIA.mkdir(parents=True, exist_ok=True)
    dest = MEDIA / name
    if src.lower().startswith(("http://", "https://")):
        req = urllib.request.Request(src, headers={"User-Agent": "ai-visualizer"})
        got = 0
        with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                got += len(chunk)
                if got > max_bytes:
                    f.close()
                    dest.unlink(missing_ok=True)
                    raise SystemExit(f"file too large: {src}")
                f.write(chunk)
    else:
        if Path(src).stat().st_size > max_bytes:
            raise SystemExit(f"file too large: {src}")
        shutil.copyfile(src, dest)
    return name


def render_clips(slides):
    """Speak each slide's "say" into a WAV in the media folder and record it
    as slide["audio"], so a phone can play the right narration per slide."""
    import subprocess
    import tempfile
    jobs = []
    for s in slides:
        if str(s.get("say") or "").strip():
            name = f"{secrets.token_hex(4)}-say.wav"
            s["audio"] = name
            jobs.append({"text": str(s["say"]), "out": str(MEDIA / name)})
    if not jobs:
        return
    if not TTS_PYTHON.is_file():
        raise SystemExit(f"voice python not found: {TTS_PYTHON}")
    MEDIA.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(jobs, f)
    try:
        subprocess.run([str(TTS_PYTHON), str(HERE / "tts_clips.py"), f.name],
                       check=True, cwd=str(HERE.parent / "backtalk"))
    finally:
        os.unlink(f.name)


def phone_has_voice():
    """Best guess from files: the phone page is live and sent a line in the last 10 minutes."""
    try:
        return (time.time() - os.path.getmtime(REMOTE / "active") < 6.0
                and time.time() - os.path.getmtime(REMOTE / "last_phone") < 600)
    except OSError:
        return False


def show(path, clips=False):
    deck = json.loads(Path(path).read_text(encoding="utf-8"))
    slides = deck.get("slides")
    if not isinstance(slides, list) or not slides:
        raise SystemExit("deck needs a non-empty \"slides\" list")
    if MEDIA.is_dir():
        shutil.rmtree(MEDIA)  # one deck at a time
    for s in slides:
        if s.get("image"):
            s["image"] = import_media(str(s["image"]), PRESENT_IMAGE_TYPES, IMAGE_MAX_BYTES)
        if s.get("video"):
            s["video"] = import_media(str(s["video"]), PRESENT_VIDEO_TYPES, VIDEO_MAX_BYTES)
    if clips:
        render_clips(slides)
    write_deck({"id": f"{time.time():.3f}", "open": True, "index": 0,
                "title": str(deck.get("title") or ""), "slides": slides})
    print(f"presenting {len(slides)} slides")


def move(arg):
    deck = read_deck()
    n = len(deck.get("slides") or [])
    if not n:
        raise SystemExit("nothing is being presented")
    cur = int(deck.get("index", 0))
    idx = {"next": cur + 1, "prev": cur - 1}.get(arg)
    if idx is None:
        idx = int(arg) - 1
    deck["index"] = max(0, min(n - 1, idx))
    deck["open"] = True
    write_deck(deck)
    print(f"slide {deck['index'] + 1} of {n}")


def close():
    deck = read_deck()
    deck["open"] = False
    write_deck(deck)
    print("closed")


def slide_secs(s):
    """How long a slide stays up: explicit "secs", else the time the
    narration in "say" takes to speak (about 2.5 words a second)."""
    if s.get("secs"):
        return float(s["secs"])
    words = len(str(s.get("say") or "").split())
    return max(5.0, words / 2.5 + 1.5)


def play(lead=0.0):
    """Step through the open deck on a timer so the slides follow the
    narration. Stops quietly if a new deck replaces this one."""
    deck = read_deck()
    slides = deck.get("slides") or []
    deck_id = deck.get("id")
    time.sleep(lead)
    for i in range(int(deck.get("index", 0)), len(slides)):
        cur = read_deck()
        if cur.get("id") != deck_id or not cur.get("open"):
            return
        cur["index"] = i
        write_deck(cur)
        time.sleep(slide_secs(slides[i]))
    time.sleep(END_HOLD_S)
    cur = read_deck()
    if cur.get("id") == deck_id and cur.get("open"):
        close()
    print("deck finished")


def main(argv):
    if len(argv) >= 2 and argv[0] == "show":
        show(argv[1], clips="--clips" in argv[2:])
    elif argv and argv[0] == "phone":
        print("phone" if phone_has_voice() else "pc")
    elif argv and argv[0] == "play":
        play(float(argv[1]) if len(argv) > 1 else 0.0)
    elif len(argv) >= 2 and argv[0] == "goto":
        move(argv[1])
    elif argv and argv[0] in ("next", "prev"):
        move(argv[0])
    elif argv and argv[0] == "close":
        close()
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
