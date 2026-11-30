#!/usr/bin/env python3
# ai-visualizer: give your AI agent a face.
# Copyright (C) 2026 Jared Rhodenizer
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ai-visualizer server. Python standard library only, nothing to install.

Serves the face gallery at http://127.0.0.1:8790/ and exposes:

  /state   polled by the faces (~8x/sec):
           {"state":  "idle|listening|thinking|speaking",
            "level":  0.0-1.0,       voice loudness while speaking
            "samples": [64 floats],  raw waveform snapshot (0s when quiet)
            "alert":  bool,          optional attention signal
            "loading": bool}         true while the voice line plays its
                                     own thinking sound (we stay quiet)
  /config  the merged ai-visualizer.json plus the list of installed
           faces, discovered by scanning the faces/ folder. Drop a new
           folder with an index.html into faces/ and it appears in the
           gallery. That is the whole plugin system. Also carries the
           per-launch chat key the chat bar needs for /say.
  /feed    the conversation for the chat bar (core.js):
           {"session", "items": [{id, ts, kind, text}], "ask"}; with
           ?session=S&since=N only items newer than N come back.
  /say     POST {"text", "files"?} from the chat bar -> one line in
           .voice_inbox, which the voice line turns into a typed turn.
           "files" are paths returned by /upload; they are appended to
           the text as "[Attached files, read them: ...]".
  /present the presentation overlay's deck, read-only: the contents of
           .voice_present/deck.json ({} when nothing is being presented).
           Written by present.py, drawn over every face by core.js.
  /present/media/<name>
           an image (png, jpg, gif, webp) or video (mp4, webm) of the deck,
           served from .voice_present/media/ with byte-range support.
           Plain file names only, no paths.
  /upload  POST one raw file (application/octet-stream, name in the
           X-File-Name header, max 25 MB) -> saved in .voice_uploads/
           under the bus folder; answers {"path", "name", "size"}.
           Same lock as /say. Uploads older than 7 days are pruned.

THE /say LOCK. Anything that can POST to 127.0.0.1 can reach this port,
including any web page open in the same browser, and a line in the inbox
is an instruction to the agent. So /say demands all of: a Host header
naming this server (defeats DNS rebinding), an Origin header naming this
server (defeats other pages), a JSON body (forces a CORS preflight we
never answer), and the random chat key minted at every launch, which
only a page served from here can read out of /config.

ALMOST READ-ONLY on the signal bus: the files written are .voice_inbox
and the attachments in .voice_uploads/.
The bus is tiny files written by a voice line (backtalk writes them
natively, github.com/jaredrhod/backtalk):

  .voice_state        idle | listening | thinking | speaking
  .voice_waveform     JSON {ts, samples: [64 floats]} while audio plays
  .voice_loading_pid  exists while the voice line plays a thinking sound
  .voice_alert        optional: non-empty file = attention needed
  .voice_feed         the conversation lines (read by /feed)
  .voice_ask          exists while the agent waits on the person
  .voice_inbox        WRITTEN by /say, consumed by the voice line

Where the bus lives comes from "bus_dir" in ai-visualizer.json (default:
this folder). Point it at your backtalk folder, or point backtalk's
"signals_dir" here. Either direction works.

Run:
  python3 server.py             the real bus
  python3 server.py --mock speaking
                                no voice line needed: /state synthesizes
                                the chosen state (idle|listening|thinking
                                |speaking) so you can see a face perform
  python3 server.py --no-open   do not auto-open the browser
Ctrl-C stops.
"""
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import sys
import threading
import time
import webbrowser
import urllib.parse
import urllib.request
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATES = {"idle", "listening", "thinking", "speaking"}
WAVEFORM_STALE_S = 0.6

DEFAULTS = {
    "name": "JARVIS",       # shown on the chip / headers, yours to change
    "badge": "",            # optional handle shown in some faces' chrome
    "face": "board",        # the default face the root URL opens
    "port": 8790,
    "bus_dir": "",          # where the .voice_* files live ("" = here)
    "thinking_sound": True, # play assets/thinking.wav while thinking
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        user = json.loads((HERE / "ai-visualizer.json").read_text())
        for k, v in user.items():
            cfg[k] = v
    except FileNotFoundError:
        pass
    except ValueError as e:
        print(f"[config] ai-visualizer.json is not valid JSON ({e}), "
              f"using defaults")
    return cfg


CFG = load_config()
BUS = Path(CFG["bus_dir"]).expanduser() if CFG.get("bus_dir") else HERE

MOCK = None
NO_OPEN = "--no-open" in sys.argv
if "--mock" in sys.argv:
    i = sys.argv.index("--mock")
    MOCK = sys.argv[i + 1] if len(sys.argv) > i + 1 else "speaking"
    if MOCK not in STATES:
        MOCK = "speaking"
PORT = int(CFG.get("port", 8790))
if "--port" in sys.argv:
    i = sys.argv.index("--port")
    PORT = int(sys.argv[i + 1])

CHAT_KEY = secrets.token_urlsafe(32)
OUR_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
OUR_ORIGINS = {"http://" + h for h in OUR_HOSTS}
SAY_MAX_BYTES = 16384
SAY_MAX_CHARS = 4000
UPLOAD_MAX_BYTES = 25 * 1024 * 1024
UPLOAD_MAX_FILES = 10
UPLOAD_KEEP_S = 7 * 24 * 3600
UPLOADS = BUS / ".voice_uploads"
PRESENT = BUS / ".voice_present"
MISSION = BUS / ".voice_mission"
PRESENT_IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}  # no svg: it can carry script
PRESENT_VIDEO_TYPES = {".mp4", ".webm"}
PREF_KEYS = ("mute_thinking", "silent")  # UI toggles the voice line reads from .voice_prefs
PRESENT_AUDIO_TYPES = {".wav"}  # narration clips rendered by present.py
_inbox_lock = threading.Lock()

# The settings page: only keys listed here can be read for editing or written.
# level: safe = edit freely, caution = may break a feature, danger = may break
# the whole system (the page makes you confirm before saving those).
_S = lambda key, label, hint, level="safe", kind="text", options=None: {
    "key": key, "label": label, "hint": hint, "level": level,
    "kind": kind, "options": options}
SETTINGS_FILES = {
    "ai-visualizer.json": {
        "title": "Visualizer (this page)", "dir": HERE,
        "fields": [
            _S("name", "Name", "Title shown on the page."),
            _S("badge", "Badge", "Optional handle shown in some faces."),
            _S("face", "Default face", "Which face the root URL opens.",
               "safe", "face"),
            _S("thinking_sound", "Thinking sound",
               "Play the thinking sound while Jarvis works.", "safe", "bool"),
            _S("port", "Port", "Changing this moves the page to a new address "
               "and breaks open tabs and shortcuts.", "danger", "int"),
            _S("bus_dir", "Bus directory", "Where the voice line files live. "
               "Wrong value = the page goes deaf.", "danger"),
        ]},
    "backtalk.json": {
        "title": "Voice line (backtalk)", "dir": BUS,
        "fields": [
            _S("name", "Name", "What the voice line calls itself."),
            _S("owner_name", "Owner name", "How you are addressed."),
            _S("greeting", "Greeting", "Spoken when a session starts."),
            _S("voice", "Voice", "TTS voice id, e.g. bm_lewis."),
            _S("model", "Model", "Everyday model."),
            _S("deep_model", "Deep model", "Heavy-thinking model."),
            _S("mic_mode", "Mic mode", "ptt = push to talk, otherwise hands free."),
            _S("ptt_key", "Push-to-talk key", "Key name, e.g. home."),
            _S("brain", "Brain", "Which engine thinks (copilot). A wrong "
               "value leaves the voice line mute.", "caution"),
            _S("stt_model", "Speech-to-text model", "Bigger = more accurate "
               "but slower. Needs a model download.", "caution"),
            _S("stt_device", "Speech-to-text device", "cpu or cuda.", "caution"),
            _S("mic_device", "Microphone", "Part of the device name.", "caution"),
            _S("console_window", "Console window", "hidden, minimized or "
               "normal. Hidden keeps consoles out of sight.", "caution"),
            _S("sms_owner_number", "SMS owner number", "Where texts are "
               "read from and sent to.", "caution"),
            _S("permission_mode", "Permission mode", "bypassPermissions lets "
               "the agent act without asking. Loosening this is a real risk.",
               "danger", "enum", ["default", "acceptEdits", "plan",
                                  "bypassPermissions"]),
            _S("agent_dir", "Agent directory", "The agent's working folder. "
               "It reads its boot rules from here.", "danger"),
            _S("extra_dirs", "Extra directories", "Extra folders the agent may "
               "touch, one per line (the vault lives here).", "danger", "list"),
            _S("barehands_state_dir", "Barehands state dir", "Internal state "
               "folder.", "danger"),
            _S("sms_reader_script", "SMS reader script", "Script run to read "
               "texts.", "danger"),
            _S("sms_twilio_module", "Twilio module", "Module used to send "
               "texts.", "danger"),
        ]},
}


def _settings_path(fname):
    return SETTINGS_FILES[fname]["dir"] / fname


def read_settings():
    out = []
    for fname, spec in SETTINGS_FILES.items():
        try:
            data = json.loads(_settings_path(fname).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        known = {f["key"] for f in spec["fields"]}
        out.append({
            "file": fname, "title": spec["title"],
            "path": str(_settings_path(fname)),
            "fields": [dict(f, value=data.get(f["key"])) for f in spec["fields"]],
            "other": {k: v for k, v in data.items() if k not in known},
        })
    return {"files": out, "faces": [f["id"] for f in list_faces()]}


def _coerce(field, v):
    kind = field["kind"]
    if kind == "bool":
        if not isinstance(v, bool):
            raise ValueError("expected true or false")
        return v
    if kind == "int":
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 65535:
            raise ValueError("expected a port number")
        return v
    if kind == "list":
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ValueError("expected a list of text lines")
        return [x.strip() for x in v if x.strip()]
    if not isinstance(v, str) or len(v) > 2000:
        raise ValueError("expected text")
    if kind == "enum" and v not in field["options"]:
        raise ValueError("not an allowed option")
    return v


def read_present():
    try:
        deck = json.loads((PRESENT / "deck.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        deck = {}
    return json.dumps(deck if isinstance(deck, dict) else {}).encode()


def _load_mission(d):
    try:
        m = json.loads((d / "mission.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(m, dict):
        return None
    if m.get("status") == "running" and time.time() - m.get("updated", 0) > 45:
        m["status"] = "lost"   # its runner stopped heartbeating
    return m


def read_missions():
    out = []
    try:
        nums = {e["id"]: e["num"] for e in json.loads(
            (MISSION / "registry.json").read_text(encoding="utf-8"))["missions"]}
    except (OSError, ValueError, KeyError, TypeError):
        nums = {}
    try:
        dirs = [d for d in MISSION.iterdir() if d.is_dir()]
    except OSError:
        dirs = []
    for d in dirs:
        m = _load_mission(d)
        if m and (m["status"] == "running"
                  or time.time() - m.get("updated", 0) < 24 * 3600):
            out.append({k: m.get(k) for k in (
                "id", "title", "task", "status", "started", "updated",
                "tools", "explanations", "intent", "self", "model")})
            out[-1]["num"] = nums.get(d.name)
    out.sort(key=lambda m: m.get("started") or 0)
    return json.dumps({"missions": out, "now": time.time()}).encode()


def read_mission(mid):
    if not re.fullmatch(r"\d{6,20}", mid or ""):
        return b"{}"
    m = _load_mission(MISSION / mid)
    return json.dumps(m or {}).encode()


def read_prefs():
    try:
        data = json.loads((BUS / ".voice_prefs").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    return {k: bool(data.get(k)) for k in PREF_KEYS}


def safe_upload_name(raw):
    # The name is display only; the stored file always gets a fresh,
    # unguessable prefix, so a name can never point outside UPLOADS.
    name = urllib.parse.unquote(raw or "").replace("\\", "/").split("/")[-1]
    name = "".join(c if c.isalnum() or c in "._- " else "_" for c in name)
    name = name.strip(" .")[:80]
    return name or "file"


def prune_uploads():
    cutoff = time.time() - UPLOAD_KEEP_S
    try:
        for p in UPLOADS.iterdir():
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
    except OSError:
        pass


def resolve_upload(path):
    # Only files /upload itself wrote may be named in a /say.
    try:
        p = Path(str(path)).resolve()
    except (OSError, ValueError):
        return None
    root = UPLOADS.resolve()
    return p if root in p.parents and p.is_file() else None


def read_feed(session, since):
    try:
        feed = json.loads((BUS / ".voice_feed").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        feed = {}
    items = feed.get("items") or []
    sess = str(feed.get("session") or "")
    if sess and sess == session:
        items = [it for it in items if int(it.get("id", 0)) > since]
    try:
        ask = json.loads((BUS / ".voice_ask").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        ask = None
    return {"session": sess, "items": items, "ask": ask}


def append_inbox(text):
    line = json.dumps({"ts": time.time(), "text": text}) + "\n"
    with _inbox_lock:
        # the voice line renames the inbox away to consume it, which can
        # collide with an open handle on Windows; retry briefly
        for attempt in range(5):
            try:
                with open(BUS / ".voice_inbox", "a", encoding="utf-8") as f:
                    f.write(line)
                return
            except PermissionError:
                time.sleep(0.05 * (attempt + 1))
        raise OSError("inbox busy")


def list_faces():
    faces = []
    fdir = HERE / "faces"
    if fdir.is_dir():
        for p in sorted(fdir.iterdir()):
            if p.is_dir() and (p / "index.html").exists():
                meta = {"id": p.name, "title": p.name.title(), "tagline": ""}
                try:
                    meta.update(json.loads((p / "face.json").read_text()))
                except (OSError, ValueError):
                    pass
                meta["id"] = p.name
                faces.append(meta)
    return faces


def mock_bus():
    t = time.time()
    level = 0.0
    samples = [0.0] * 64
    if MOCK == "speaking":
        level = abs(math.sin(t * 6.0)) * 0.85
        samples = [
            (math.sin(i * 0.55 + t * 9.0) * 0.6
             + math.sin(i * 1.7 - t * 13.0) * 0.4)
            * 9000.0 * (0.35 + 0.65 * abs(math.sin(t * 2.6)))
            for i in range(64)
        ]
    return {"state": MOCK, "level": level, "samples": samples,
            "alert": False, "loading": MOCK == "thinking",
            # Faked so the usage readout can be looked at without
            # spending a real session to make it appear.
            "rate_limits": {
                "five_hour": {"utilization": 0.34, "resets_at": t + 9200},
                "seven_day": {"utilization": 0.61, "resets_at": t + 288000},
            }}


def read_bus():
    if MOCK:
        return mock_bus()
    try:
        state = (BUS / ".voice_state").read_text().strip().lower()
        if state not in STATES:
            state = "idle"
    except OSError:
        state = "idle"
    level = 0.0
    samples = [0.0] * 64
    try:
        payload = json.loads((BUS / ".voice_waveform").read_text())
        age = time.time() - float(payload.get("ts", 0))
        raw = payload.get("samples") or []
        if raw and age < WAVEFORM_STALE_S:
            # A fresh waveform IS speech, whatever the state file says.
            state = "speaking"
            samples = [float(s) for s in raw[:64]]
            mean = sum(abs(s) for s in samples) / len(samples)
            level = min(1.0, mean / 3000.0)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        alert = (BUS / ".voice_alert").stat().st_size > 0
    except OSError:
        alert = False
    loading = (BUS / ".voice_loading_pid").exists()
    # Absent unless the voice line was told to publish it, which is the
    # normal case: it is the account holder's own spend and it stays off
    # until asked for. An empty dict simply means no readout.
    rate_limits = {}
    try:
        rate_limits = json.loads((BUS / ".voice_rate_limits").read_text())
    except (OSError, ValueError):
        pass
    return {"state": state, "level": level, "samples": samples,
            "alert": alert, "loading": loading, "rate_limits": rate_limits}


class Handler(BaseHTTPRequestHandler):
    def _host_ok(self):
        return (self.headers.get("Host") or "").lower() in OUR_HOSTS

    def do_GET(self):
        path, _, query = self.path.partition("?")
        try:
            if not self._host_ok():
                self._send(b"forbidden", "text/plain", 403)
            elif path == "/state":
                self._send(json.dumps(read_bus()).encode(),
                           "application/json")
            elif path == "/config":
                out = {"name": CFG["name"], "badge": CFG["badge"],
                       "face": CFG["face"],
                       "thinking_sound": bool(CFG["thinking_sound"]),
                       "faces": list_faces(),
                       "chat": MOCK is None, "chat_key": CHAT_KEY}
                self._send(json.dumps(out).encode(), "application/json")
            elif path == "/feed":
                q = urllib.parse.parse_qs(query)
                try:
                    since = int((q.get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                session = (q.get("session") or [""])[0]
                body = (read_feed(session, since) if MOCK is None
                        else {"session": "", "items": [], "ask": None})
                self._send(json.dumps(body).encode(), "application/json")
            elif path == "/present":
                self._send(read_present(), "application/json")
            elif path == "/missions":
                self._send(read_missions(), "application/json")
            elif path == "/mission":
                q = urllib.parse.parse_qs(query)
                self._send(read_mission((q.get("id") or [""])[0]),
                           "application/json")
            elif path == "/settings":
                self._send(json.dumps(read_settings()).encode(),
                           "application/json")
            elif path == "/prefs":
                self._send(json.dumps(read_prefs()).encode(), "application/json")
            elif path.startswith("/present/media/"):
                self._present_media(path[len("/present/media/"):])
            else:
                self._static(path)
        except ConnectionError:
            # THE WHOLE FAMILY, not one member of it. A tab closed or
            # reloaded mid-response raises ConnectionResetError, which is a
            # SIBLING of BrokenPipeError rather than a subclass -- so
            # catching only BrokenPipeError sent it to the generic branch
            # below, which then wrote a 500 back down the socket that had
            # just died and raised a SECOND, uncaught error from inside
            # flush_headers(). One disconnect, two tracebacks. ConnectionError
            # is the common parent of Reset, Broken, Aborted and Refused.
            pass
        except Exception as e:
            body = json.dumps({"error": str(e)}).encode()
            try:
                self._send(body, "application/json", 500)
            except ConnectionError:
                # A real error AND the client already gone. There is nobody
                # left to tell; saying so twice helps no one.
                pass

    def do_POST(self):
        try:
            path = self.path.split("?")[0]
            if path == "/upload":
                self._upload()
            elif path == "/prefs":
                self._prefs()
            elif path == "/settings":
                self._settings_save()
            elif path == "/mission-say":
                self._mission_say()
            elif path == "/mission-dismiss":
                self._mission_dismiss()
            else:
                self._say()
        except ConnectionError:
            pass
        except Exception as e:
            try:
                self._send(json.dumps({"error": str(e)}).encode(),
                           "application/json", 500)
            except ConnectionError:
                pass

    def _locked_out(self):
        # every lock must hold; see THE /say LOCK in the module docstring
        if (not self._host_ok()
                or self.headers.get("Origin") not in OUR_ORIGINS
                or not secrets.compare_digest(
                    self.headers.get("X-Chat-Key") or "", CHAT_KEY)):
            self._send(b'{"error":"forbidden"}', "application/json", 403)
            return True
        return False

    def _content_length(self):
        try:
            return int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return -1

    def _settings_save(self):
        # same locks as /say; body {file, changes:{key:value}, confirm:[keys]}.
        # Only schema keys are writable; danger keys must be confirmed.
        if self._locked_out():
            return
        n = self._content_length()
        if n <= 0 or n > 65536:
            self._send(b'{"error":"bad length"}', "application/json", 413)
            return
        try:
            body = json.loads(self.rfile.read(n))
            fname, changes = body["file"], body["changes"]
            confirm = set(body.get("confirm") or [])
            spec = SETTINGS_FILES[fname]
            if not isinstance(changes, dict):
                raise ValueError("changes must be an object")
        except (ValueError, KeyError, TypeError):
            self._send(b'{"error":"bad request"}', "application/json", 400)
            return
        fields = {f["key"]: f for f in spec["fields"]}
        clean = {}
        for k, v in changes.items():
            f = fields.get(k)
            if f is None:
                self._send(json.dumps({"error": f"{k}: not editable"}).encode(),
                           "application/json", 400)
                return
            if f["level"] == "danger" and k not in confirm:
                self._send(json.dumps({"error": f"{k}: needs confirmation"}).encode(),
                           "application/json", 409)
                return
            try:
                clean[k] = _coerce(f, v)
            except ValueError as e:
                self._send(json.dumps({"error": f"{k}: {e}"}).encode(),
                           "application/json", 400)
                return
        path = _settings_path(fname)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):
            self._send(b'{"error":"existing file is not valid JSON"}',
                       "application/json", 409)
            return
        data.update(clean)
        if path.exists():
            shutil.copyfile(path, path.with_suffix(".json.bak"))
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
        self._send(json.dumps({"ok": True, "saved": sorted(clean)}).encode(),
                   "application/json")

    def _mission_say(self):
        # same locks as /say; one line of feedback for a running mission
        if self._locked_out():
            return
        n = self._content_length()
        if n <= 0 or n > 4096:
            self._send(b'{"error":"bad length"}', "application/json", 413)
            return
        try:
            body = json.loads(self.rfile.read(n))
            mid, text = str(body["id"]), str(body["text"]).strip()
        except (ValueError, KeyError, TypeError):
            self._send(b'{"error":"bad json"}', "application/json", 400)
            return
        d = MISSION / mid
        m = _load_mission(d) if re.fullmatch(r"\d{6,20}", mid) else None
        if not text or not m or m.get("status") != "running":
            self._send(b'{"error":"not running"}', "application/json", 409)
            return
        with open(d / "feedback.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"text": text[:2000]}) + "\n")
        self._send(b'{"ok":true}', "application/json")

    def _mission_dismiss(self):
        # the close button: marks the mission dismissed; backtalk's registry
        # sync then drops it from registry.json
        if self._locked_out():
            return
        n = self._content_length()
        if n <= 0 or n > 4096:
            self._send(b'{"error":"bad length"}', "application/json", 413)
            return
        try:
            mid = str(json.loads(self.rfile.read(n))["id"])
        except (ValueError, KeyError, TypeError):
            self._send(b'{"error":"bad json"}', "application/json", 400)
            return
        d = MISSION / mid
        m = _load_mission(d) if re.fullmatch(r"\d{6,20}", mid) else None
        if not m or m.get("status") == "running":
            self._send(b'{"error":"not closable"}', "application/json", 409)
            return
        (d / "dismissed").write_text("1")
        self._send(b'{"ok":true}', "application/json")

    def _prefs(self):
        # same locks as /say; a small JSON body of known boolean keys only
        if self._locked_out():
            return
        n = self._content_length()
        if n <= 0 or n > 1024:
            self._send(b'{"error":"bad length"}', "application/json", 413)
            return
        try:
            body = json.loads(self.rfile.read(n))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._send(b'{"error":"bad json"}', "application/json", 400)
            return
        prefs = read_prefs()
        for k in PREF_KEYS:
            if k in body:
                prefs[k] = bool(body[k])
        tmp = BUS / ".voice_prefs.tmp"
        tmp.write_text(json.dumps(prefs), encoding="utf-8")
        os.replace(tmp, BUS / ".voice_prefs")
        self._send(json.dumps(prefs).encode(), "application/json")

    def _upload(self):
        # One raw file per request. application/octet-stream is not a
        # CORS-safelisted type, so like /say it forces a preflight we never
        # answer, on top of the key, Host and Origin locks.
        if self._locked_out():
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0]
        if ctype.strip().lower() != "application/octet-stream":
            self._send(b'{"error":"octet-stream only"}', "application/json", 415)
            return
        n = self._content_length()
        if n <= 0 or n > UPLOAD_MAX_BYTES:
            self._send(b'{"error":"bad length"}', "application/json", 413)
            return
        if MOCK is not None:
            self._send(b'{"error":"mock mode, no voice line"}',
                       "application/json", 409)
            return
        name = safe_upload_name(self.headers.get("X-File-Name"))
        UPLOADS.mkdir(parents=True, exist_ok=True)
        prune_uploads()
        dest = UPLOADS / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}-{name}"
        left = n
        with open(dest, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(65536, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            dest.unlink(missing_ok=True)
            self._send(b'{"error":"upload cut short"}', "application/json", 400)
            return
        self._send(json.dumps({"path": str(dest.resolve()), "name": name,
                               "size": n}).encode(), "application/json")

    def _say(self):
        if self.path.split("?")[0] != "/say":
            self._send(b"not found", "text/plain", 404)
            return
        if self._locked_out():
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0]
        if ctype.strip().lower() != "application/json":
            self._send(b'{"error":"json only"}', "application/json", 415)
            return
        n = self._content_length()
        if n <= 0 or n > SAY_MAX_BYTES:
            self._send(b'{"error":"bad length"}', "application/json", 413)
            return
        try:
            body = json.loads(self.rfile.read(n))
            text = str(body.get("text") or "")
            names = body.get("files") or []
        except (ValueError, AttributeError):
            self._send(b'{"error":"bad json"}', "application/json", 400)
            return
        if not isinstance(names, list) or len(names) > UPLOAD_MAX_FILES:
            self._send(b'{"error":"bad files"}', "application/json", 400)
            return
        files = [resolve_upload(p) for p in names]
        if any(f is None for f in files):
            self._send(b'{"error":"unknown file"}', "application/json", 400)
            return
        text = " ".join(text.split())
        if (not text and not files) or len(text) > SAY_MAX_CHARS:
            self._send(b'{"error":"empty or too long"}',
                       "application/json", 400)
            return
        if MOCK is not None:
            self._send(b'{"error":"mock mode, no voice line"}',
                       "application/json", 409)
            return
        if files:
            # The inbox is one line of text, so attachments travel as paths
            # the agent can open with its own file tools (images included).
            listed = "; ".join(str(f) for f in files)
            text = (text + " " if text else "") + f"[Attached files, read them: {listed}]"
        append_inbox(text)
        self._send(json.dumps({"ok": True, "text": text}).encode(),
                   "application/json")

    def _present_media(self, raw):
        name = urllib.parse.unquote(raw)
        target = PRESENT / "media" / name
        if ("/" in name or "\\" in name
                or target.suffix.lower() not in (PRESENT_IMAGE_TYPES | PRESENT_VIDEO_TYPES | PRESENT_AUDIO_TYPES)
                or not target.is_file()):
            self._send(b"not found", "text/plain", 404)
            return
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        size = target.stat().st_size
        rng = self.headers.get("Range") or ""
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
        if m and (m.group(1) or m.group(2)):
            # video elements ask for byte ranges so a clip can seek and start fast
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start, end = max(0, size - int(m.group(2))), size - 1
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            with open(target, "rb") as f:
                f.seek(start)
                body = f.read(end - start + 1)
            self.send_response(206)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(target, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _static(self, path):
        if path == "/":
            path = "/index.html"
        target = (HERE / path.lstrip("/")).resolve()
        if target != HERE and HERE not in target.parents:
            self._send(b"not found", "text/plain", 404)
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            self._send(b"not found", "text/plain", 404)
            return
        ctype = mimetypes.guess_type(str(target))[0] or \
            "application/octet-stream"
        self._send(target.read_bytes(), ctype)

    def _send(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    mode = f"MOCK={MOCK}" if MOCK else f"bus: {BUS}"
    root = f"http://127.0.0.1:{PORT}/"
    # The browser opens on the configured face; the gallery stays at "/" for switching.
    face = CFG.get("face", "")
    url = f"{root}faces/{face}/" if face and (HERE / "faces" / face / "index.html").exists() else root
    # ALREADY RUNNING IS NOT AN ERROR, and treating it as one was the whole
    # bug. Closing the browser tab does not stop this server; it keeps going
    # headless. Relaunching then failed to bind, died before the line that
    # opens the browser, and took the traceback with it when the launcher
    # window closed. The end-user symptom was "I can hear my agent but the
    # face never shows up", with the face running perfectly the entire time.
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        if e.errno not in (errno.EADDRINUSE, errno.EACCES):
            raise
        # Something holds the port. Ask it whether it is us before claiming
        # anything: a stranger on this port is a different problem and
        # deserves a different sentence.
        mine = False
        try:
            with urllib.request.urlopen(root + "state", timeout=2) as r:
                mine = r.status == 200
        except Exception:
            mine = False
        if mine:
            print(f"already running at {root}  opening it instead", flush=True)
            if not NO_OPEN:
                webbrowser.open(url)
            sys.exit(0)
        print(f"port {PORT} is taken by something that is not this server.",
              flush=True)
        print("Close whatever is using it, or set a different \"port\" in "
              "ai-visualizer.json.", flush=True)
        sys.exit(1)
    srv.allow_reuse_address = True
    print(f"ai-visualizer on {root}  opening {url}  ({mode})  Ctrl-C stops", flush=True)
    if not NO_OPEN:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
